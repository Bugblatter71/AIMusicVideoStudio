"""
Media streaming and HTTP range request handler for Music Video Generation Studio.
Serves audio stems, anchor portraits, scene preview clips, and progressive masters.
"""

import json
import mimetypes
import re
import shutil
import subprocess
import sys
from http import HTTPStatus
from pathlib import Path
from urllib.parse import unquote, urlparse, parse_qs


def _srv():
    mod = sys.modules.get("work.ui.server") or sys.modules.get("server")
    if mod is not None:
        return mod
    try:
        from work.ui import server
        return server
    except ImportError:
        import server
        return server


def _stream_file_slice(file_path: Path, wfile, start: int, length: int) -> None:
    """Streams byte range in short open/read/close bursts so paused video players don't lock files on Windows."""
    pos, remaining = start, length
    read_block, write_chunk = 512 * 1024, 64 * 1024
    try:
        while remaining > 0:
            with open(file_path, "rb") as f:
                f.seek(pos)
                buf = f.read(min(read_block, remaining))
            if not buf:
                break
            mv = memoryview(buf)
            for off in range(0, len(mv), write_chunk):
                wfile.write(mv[off: off + write_chunk])
            pos += len(buf)
            remaining -= len(buf)
    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, FileNotFoundError, OSError):
        pass


def _perf_cache():
    try:
        from pipeline import perf_cache
        return perf_cache
    except ImportError:
        from work.pipeline import perf_cache
        return perf_cache


def stream_file_with_range(handler, file_path: Path):
    """Streams a file over HTTP supporting 206 Partial Content range requests."""
    st = file_path.stat()
    file_size = st.st_size
    _EXT_MIME = {".flac": "audio/flac", ".wav": "audio/wav", ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".mp4": "video/mp4", ".webm": "video/webm", ".webp": "image/webp"}
    mime_type = _EXT_MIME.get(file_path.suffix.lower()) or mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
    mime_type = mime_type or "application/octet-stream"

    hdrs = getattr(handler, "headers", None) or {}
    range_header = hdrs.get("Range")
    if range_header:
        match = re.match(r"bytes=(\d+)-(\d*)", range_header)
        if match:
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else file_size - 1
            end = min(end, file_size - 1)
            length = end - start + 1

            handler.send_response(HTTPStatus.PARTIAL_CONTENT)
            handler.send_header("Content-Type", mime_type)
            handler.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            handler.send_header("Content-Length", str(length))
            handler.send_header("Accept-Ranges", "bytes")
            handler.send_header("Access-Control-Allow-Origin", "*")
            handler.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            handler.end_headers()

            _stream_file_slice(file_path, handler.wfile, start, length)
            return

    etag = f'W/"{st.st_mtime_ns}-{file_size}"'
    if hdrs.get("If-None-Match") == etag:
        handler.send_response(HTTPStatus.NOT_MODIFIED)
        handler.send_header("ETag", etag)
        handler.send_header("Access-Control-Allow-Origin", "*")
        handler.end_headers()
        return

    raw_qs = urlparse(getattr(handler, "path", "")).query
    is_stamped_img = ("t=" in raw_qs) and file_path.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")
    cc = "private, max-age=3600" if is_stamped_img else "no-cache, no-store, must-revalidate"

    # Normal full file transfer
    handler.send_response(HTTPStatus.OK)
    handler.send_header("Content-Type", mime_type)
    handler.send_header("Content-Length", str(file_size))
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("ETag", etag)
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Cache-Control", cc)
    handler.end_headers()

    _stream_file_slice(file_path, handler.wfile, 0, file_size)


try:
    from server_security import resolve_path_under_dir, resolve_project_dir_safe
except ImportError:
    try:
        from work.ui.server_security import resolve_path_under_dir, resolve_project_dir_safe
    except ImportError:
        from ui.server_security import resolve_path_under_dir, resolve_project_dir_safe


def _load_takes_manifest_raw(proj_dir: Path) -> dict:
    mf = Path(proj_dir) / "work" / "takes_manifest.json"
    if not mf.is_file():
        return {}
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def resolve_active_take_clip_path(proj_dir: Path, sid: str, manifest_data: dict | None = None) -> tuple[Path | None, dict | None]:
    """Resolves a scene's active_take_id from takes_manifest.json to a concrete MP4 on disk."""
    m_data = manifest_data if isinstance(manifest_data, dict) else _load_takes_manifest_raw(proj_dir)
    sd = next((v for k, v in m_data.get("scenes", {}).items() if str(k).upper() == str(sid).upper()), {})
    aid = sd.get("active_take_id")
    t_obj = next((t for t in sd.get("takes", []) if t.get("take_id") == aid), None)
    if not t_obj:
        return None, None
    try:
        from pipeline.project_paths import resolve_project_dirs
        _rrel = resolve_project_dirs(proj_dir).get("renders_rel", "work/renders")
    except Exception:
        _rrel = "work/renders"
    act_rel = f"{_rrel}/{t_obj['out_name']}.mp4" if t_obj.get("out_name") else ""
    v_rel = f"{_rrel}/{t_obj['vault_rel_mp4']}" if t_obj.get("vault_rel_mp4") else ""
    for rp in (t_obj.get("file_path") or "", v_rel, act_rel):
        if rp and (Path(proj_dir) / rp).is_file():
            return Path(proj_dir) / rp, t_obj
    return None, t_obj


def apply_active_manifest_clips(proj_dir: Path, existing_clips: dict[str, dict]) -> None:
    """Aligns canonical scene entries in collect_project_clips with takes_manifest.json active_take_id."""
    m_data = _load_takes_manifest_raw(proj_dir)
    for m_sid in m_data.get("scenes", {}):
        fp, t_obj = resolve_active_take_clip_path(proj_dir, m_sid, m_data)
        if not fp or not t_obj:
            continue
        cur = existing_clips.get(m_sid) or existing_clips.get(m_sid.upper())
        if cur and "pass2" in str(cur.get("filename") or "").lower() and (t_obj.get("pass_num") == 1 or "pass1" in fp.name.lower()):
            continue
        act_name = f"{t_obj['out_name']}.mp4" if t_obj.get("out_name") else fp.name
        c_inf = existing_clips.get(act_name) or {
            "filename": fp.name,
            "path": fp.relative_to(proj_dir).as_posix(),
            "size_bytes": fp.stat().st_size,
            "mtime": fp.stat().st_mtime,
        }
        for sv in (m_sid, m_sid.upper(), m_sid.lower()):
            existing_clips[sv] = c_inf


def handle_media_stream(handler, subpath: str):
    """Resolves and serves media streams (audio, anchor, clips, master) for a project."""
    srv = _srv()
    subpath = unquote(subpath)
    parts = subpath.strip("/").split("/")
    if len(parts) < 2:
        handler.send_error_json("Invalid media path", status=HTTPStatus.NOT_FOUND)
        return

    slug = parts[0]
    proj_dir = resolve_project_dir_safe(srv.PROJECTS_DIR, slug)
    if proj_dir is None or not proj_dir.is_dir():
        handler.send_error_json("Project not found", status=HTTPStatus.NOT_FOUND)
        return

    target_file: Path | None = None
    category = parts[1]
    try:
        from pipeline.project_paths import resolve_project_dirs, resolve_vault_media_path
    except ImportError:
        from work.pipeline.project_paths import resolve_project_dirs, resolve_vault_media_path
    pdirs_media = resolve_project_dirs(proj_dir)

    parsed_url = urlparse(getattr(handler, "path", ""))
    qs = parse_qs(parsed_url.query)
    req_take_id = qs.get("take", [None])[0]

    if req_take_id and category in ("clip", "strip"):
        rdir_cfg = pdirs_media["renders"]
        manifest_file = proj_dir / "work" / "takes_manifest.json"
        if manifest_file.is_file():
            try:
                m_data = json.loads(manifest_file.read_text(encoding="utf-8"))
                pk, rk = ("file_path", "vault_rel_mp4") if category == "clip" else ("strip_path", "vault_rel_strip")
                for s_data in m_data.get("scenes", {}).values():
                    for t in s_data.get("takes", []):
                        if t.get("take_id") == req_take_id:
                            cand = resolve_vault_media_path(proj_dir, rdir_cfg, t, path_key=pk, rel_key=rk) if resolve_vault_media_path else None
                            if cand is None:
                                rel_val = t.get(rk)
                                if rel_val and (rdir_cfg / rel_val).is_file():
                                    cand = rdir_cfg / rel_val
                            if cand is not None and cand.is_file():
                                target_file = cand
                                break
                    if target_file is not None:
                        break
            except Exception:
                pass
        if target_file is None:
            takes_root = rdir_cfg / "takes"
            if takes_root.is_dir():
                cand_name = f"{req_take_id}.mp4" if category == "clip" else f"{req_take_id}_strip.jpg"
                for cand in takes_root.rglob(cand_name):
                    if cand.is_file():
                        target_file = cand
                        break

    if target_file is not None:
        pass
    elif category == "audio" and len(parts) >= 3:
        rel = "/".join(parts[2:])
        cand = resolve_path_under_dir(proj_dir / "audio", rel)
        target_file = cand if (cand and cand.is_file()) else resolve_path_under_dir(proj_dir, rel)
    elif category == "ref" and len(parts) >= 3:
        ref_parts = parts[2:]
        if any(pt in ("..", "") for pt in ref_parts):
            handler.send_error(403, "Forbidden path traversal")
            return
        rel_target = "/".join(ref_parts)
        for bdir in [proj_dir, proj_dir / "references", proj_dir / "work" / "ref_sheets"]:
            c2 = (bdir / rel_target).resolve()
            try:
                c2.relative_to(bdir.resolve())
                if c2.is_file():
                    target_file = c2
                    break
            except ValueError:
                pass
    elif category == "anchor" and len(parts) >= 3:
        raw_target = "/".join(parts[2:])
        rel_cand = (proj_dir / raw_target).resolve()
        try:
            rel_cand.relative_to(proj_dir.resolve())
            if rel_cand.is_file():
                target_file = rel_cand
        except ValueError:
            pass
        filename = Path(raw_target).name
        aid = srv.extract_anchor_id(filename)

        primary_anchor_dirs = [d for d in [pdirs_media["anchors"]] if d.is_dir()]
        ref_dirs = [d for d in [proj_dir / "references", proj_dir / "work" / "ref_sheets"] if d and d.is_dir()]
        image_exts = {".jpg", ".jpeg", ".png", ".webp"}

        if target_file is None and aid:
            for cdir in primary_anchor_dirs:
                for img in sorted(cdir.iterdir()):
                    if img.is_file() and any(img.name.lower().endswith(ext) for ext in image_exts):
                        if srv.extract_anchor_id(img.name) == aid:
                            target_file = img
                            break
                if target_file is not None:
                    break

            if target_file is None:
                for cdir in ref_dirs:
                    for img in sorted(cdir.iterdir()):
                        if img.is_file() and any(img.name.lower().endswith(ext) for ext in image_exts):
                            if srv.extract_anchor_id(img.name) == aid:
                                target_file = img
                                break
                    if target_file is not None:
                        break

        if target_file is None:
            candidate_dirs = [
                pdirs_media["anchors"],
                proj_dir / "references",
                proj_dir / "work" / "ref_sheets",
                proj_dir,
            ]
            for cdir in candidate_dirs:
                cand = cdir / filename
                if cand.is_file():
                    target_file = cand
                    break
                for ext in image_exts:
                    cand_ext = cdir / f"{Path(filename).stem}{ext}"
                    if cand_ext.is_file():
                        target_file = cand_ext
                        break
                if target_file is not None:
                    break

        if target_file is None and aid:
            for cand_dir in [pdirs_media["anchors"], proj_dir / "references", proj_dir / "work" / "ref_sheets"]:
                for ext in image_exts:
                    c = cand_dir / f"{aid}{ext}"
                    if c.is_file():
                        target_file = c
                        break
                if target_file is not None:
                    break
    elif category == "clip" and len(parts) >= 3:
        clip_name = Path("/".join(parts[2:])).name
        target_stem = Path(clip_name).stem

        candidate_dirs = [d for d in (pdirs_media["trimmed"], pdirs_media["renders"]) if d and d.is_dir()]

        for cdir in candidate_dirs:
            cand = cdir / clip_name
            if cand.is_file():
                target_file = cand
                break

        if target_file is None:
            for cdir in candidate_dirs:
                if not cdir.is_dir():
                    continue
                for mp4 in cdir.glob("*.mp4"):
                    if mp4.stem == target_stem:
                        target_file = mp4
                        break
                if target_file is not None:
                    break

        if target_file is None:
            m_scene = re.match(r"^(S\d{1,2}[a-z]?)", target_stem, re.IGNORECASE)
            if m_scene:
                sid = m_scene.group(1).upper()
                target_file, _ = resolve_active_take_clip_path(proj_dir, sid)
                if target_file is None:
                    matching_clips = [
                        f for cdir in candidate_dirs if cdir.is_dir()
                        for f in cdir.glob("*.mp4")
                        if f.stem.startswith(f"{target_stem}_") or srv.is_scene_match(sid, f.stem, sid)
                    ]
                    if matching_clips:
                        target_file = max(matching_clips, key=lambda f: (
                            -100 if "placeholder" in f.name.lower() else (
                                50 if "pass2_final" in f.name.lower() else (
                                    45 if "pass2" in f.name.lower() else (
                                        30 if "pass1" in f.name.lower() else (
                                            20 if "trimmed" in str(f).lower() else 40
                                        )
                                    )
                                )
                            ),
                            f.stat().st_mtime
                        ))
    elif category == "master":
        if len(parts) >= 3:
            master_name = "/".join(parts[2:])
            cand = resolve_path_under_dir(proj_dir, master_name)
            if cand and cand.is_file():
                target_file = cand
            else:
                cand_work = resolve_path_under_dir(proj_dir / "work", master_name)
                if cand_work and cand_work.is_file():
                    target_file = cand_work
        if target_file is None:
            candidates = []
            for pattern in ("*Master*.mp4", "*master*.mp4"):
                for c in proj_dir.glob(pattern):
                    if not c.name.endswith(".tmp.mp4") and c.is_file():
                        candidates.append(c)
                for c in (proj_dir / "work").glob(pattern):
                    if not c.name.endswith(".tmp.mp4") and c.is_file():
                        candidates.append(c)
            if candidates:
                candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                target_file = candidates[0]
    elif category == "strip" and len(parts) >= 3:
        raw_target = "/".join(parts[2:])
        raw_sid = Path(raw_target).stem.replace("_strip", "")

        strips_dirs = [d for d in [pdirs_media["strips"], proj_dir / "work" / "strips"] if d.is_dir()]
        if not strips_dirs:
            pdirs_media["strips"].mkdir(parents=True, exist_ok=True)
            strips_dirs = [pdirs_media["strips"]]
        strips_dir = strips_dirs[0]

        # 1. Search for existing strip file
        strip_file = None
        for sdir in strips_dirs:
            exact_cand = sdir / f"{raw_sid}_strip.jpg"
            if exact_cand.is_file():
                strip_file = exact_cand
                break
            for s in sdir.glob("*_strip.jpg"):
                if s.stem.replace("_strip", "").lower() == raw_sid.lower():
                    strip_file = s
                    break
            if strip_file:
                break

        # 2. Find best rendered clip for this scene
        candidate_clips = []
        for cdir in [pdirs_media["trimmed"], pdirs_media["renders"]]:
            if cdir.is_dir():
                for c in cdir.glob("*.mp4"):
                    if c.name.endswith(".tmp.mp4"):
                        continue
                    if re.search(rf"(?:^|_)({re.escape(raw_sid)})(?:[_\.]|$)", c.name, re.IGNORECASE):
                        candidate_clips.append(c)

        matched_clip = None
        if candidate_clips:
            candidate_clips.sort(key=lambda p: (
                50 if "pass2_final" in p.name.lower() else (
                    45 if "pass2" in p.name.lower() else (
                        40 if "renders" in str(p).lower() and "pass1" not in p.name.lower() else (
                            30 if "pass1" in p.name.lower() else (
                                20 if "trimmed" in str(p).lower() else 10
                            )
                        )
                    )
                ),
                p.stat().st_mtime
            ), reverse=True)
            matched_clip = candidate_clips[0]

        # 3. Auto-generate strip if missing, outdated, or legacy 5-frame strip mismatches scene duration
        needs_regen = False
        target_n = 5
        dur = 5.0
        pcache = _perf_cache()
        if matched_clip:
            clip_newer = bool(strip_file and strip_file.is_file() and matched_clip.stat().st_mtime > strip_file.stat().st_mtime)
            fast_ok = False
            if strip_file and strip_file.is_file() and not clip_newer:
                if pcache.strip_cache_is_valid(strip_file, matched_clip):
                    fast_ok = True
                else:
                    dims = pcache.read_jpeg_dimensions(strip_file)
                    if dims and dims[0] >= 100 and dims[1] >= 50:
                        cur_n = max(1, round((dims[0] / max(1, dims[1])) / (16.0 / 9.0)))
                        if cur_n != 5:
                            pcache.strip_cache_mark(strip_file, matched_clip, True)
                            fast_ok = True
            if not fast_ok:
                ffprobe_bin = srv.WORKSPACE_ROOT / "tools" / "ffprobe.exe"
                if ffprobe_bin.exists():
                    try:
                        cmd_probe = [
                            str(ffprobe_bin), "-v", "error",
                            "-show_entries", "format=duration",
                            "-of", "default=noprint_wrappers=1:nokey=1",
                            str(matched_clip)
                        ]
                        dur = float(subprocess.check_output(cmd_probe).decode().strip() or 5.0)
                    except Exception:
                        dur = 5.0

                target_n = max(2, min(30, round(dur / 1.0)))
                if not strip_file or not strip_file.exists() or clip_newer:
                    needs_regen = True
                else:
                    dims = pcache.read_jpeg_dimensions(strip_file)
                    if dims and dims[0] >= 100 and dims[1] >= 50:
                        cur_n = max(1, round((dims[0] / max(1, dims[1])) / (16.0 / 9.0)))
                        if cur_n != target_n:
                            needs_regen = True
                        else:
                            pcache.strip_cache_mark(strip_file, matched_clip, True)
                    elif ffprobe_bin.exists():
                        try:
                            cmd_dim = [str(ffprobe_bin), "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(strip_file)]
                            dim_str = subprocess.check_output(cmd_dim).decode().strip()
                            dim_parts = dim_str.split(",") if dim_str else []
                            if len(dim_parts) == 2 and dim_parts[0].isdigit() and dim_parts[1].isdigit():
                                w, h = int(dim_parts[0]), int(dim_parts[1])
                                if w >= 100 and h >= 50 and max(1, round((w / max(1, h)) / (16.0 / 9.0))) != target_n:
                                    needs_regen = True
                        except Exception:
                            pass

        if needs_regen and matched_clip:
            ffmpeg_bin = srv.WORKSPACE_ROOT / "tools" / "ffmpeg.exe"
            if ffmpeg_bin.exists():
                out_cand = strips_dir / f"{raw_sid}_strip.jpg"
                try:
                    r = target_n / max(dur, 0.5)
                    cmd = [
                        str(ffmpeg_bin), "-y", "-i", str(matched_clip),
                        "-vf", f"fps={r:.4f},scale=-1:144,tile={target_n}x1",
                        "-frames:v", "1", "-update", "1", "-q:v", "2", str(out_cand)
                    ]
                    subprocess.run(cmd, capture_output=True, timeout=10)
                    if out_cand.exists():
                        strip_file = out_cand
                        pcache.strip_cache_mark(strip_file, matched_clip, True)
                except Exception as e:
                    print(f"[Strip Regen Error] {e}")

        if strip_file and strip_file.exists():
            target_file = strip_file
    elif category in ("renders", "critique") and len(parts) >= 3:
        rel_parts = [pt for pt in parts[2:] if pt]
        if any(pt in ("..", ".") for pt in rel_parts):
            handler.send_error_json("Forbidden path traversal", status=HTTPStatus.FORBIDDEN)
            return
        base_dir = (proj_dir / "work" / "critique") if category == "critique" else pdirs_media["renders"]
        if rel_parts:
            cand = resolve_path_under_dir(base_dir, "/".join(rel_parts))
            if cand is not None and cand.is_file():
                target_file = cand

    if target_file is None or not target_file.is_file():
        handler.send_error_json(f"File not found: {subpath}", status=HTTPStatus.NOT_FOUND)
        return
    try:
        target_file.resolve().relative_to(proj_dir.resolve())
    except ValueError:
        handler.send_error_json("Forbidden path traversal", status=HTTPStatus.FORBIDDEN)
        return

    stream_file_with_range(handler, target_file)


def handle_static_file(handler, srv, raw_path: str) -> None:
    """Serves static HTML/CSS/JS/help assets safely from `srv.STATIC_DIR`."""
    import mimetypes
    from http import HTTPStatus

    rel_path = raw_path.strip("/")
    if not rel_path or rel_path == "index.html":
        file_path = srv.STATIC_DIR / "index.html"
    else:
        file_path = (srv.STATIC_DIR / rel_path).resolve()

    try:
        file_path.relative_to(srv.STATIC_DIR)
    except ValueError:
        handler.send_error_json("Access denied", status=HTTPStatus.FORBIDDEN)
        return

    if not file_path.is_file():
        handler.send_error_json("Asset not found", status=HTTPStatus.NOT_FOUND)
        return

    mime_type, _ = mimetypes.guess_type(str(file_path))
    mime_type = mime_type or "text/plain"
    if file_path.suffix in (".html", ".css", ".js"):
        mime_type += "; charset=utf-8"

    st = file_path.stat()
    etag = f'W/"{st.st_mtime_ns}-{st.st_size}"'
    hdrs = getattr(handler, "headers", None) or {}
    if hdrs.get("If-None-Match") == etag:
        handler.send_response(HTTPStatus.NOT_MODIFIED)
        handler.send_header("ETag", etag)
        handler.send_header("Access-Control-Allow-Origin", "*")
        handler.end_headers()
        return

    raw_qs = urlparse(getattr(handler, "path", "")).query
    is_versioned_asset = ("v=" in raw_qs) and file_path.suffix.lower() in (".css", ".js")
    cc = "public, max-age=3600" if is_versioned_asset else "no-cache, must-revalidate"

    data = file_path.read_bytes()
    handler.send_response(HTTPStatus.OK)
    handler.send_header("Content-Type", mime_type)
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("ETag", etag)
    handler.send_header("Cache-Control", cc)
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.end_headers()
    handler.wfile.write(data)


def handle_get_waveform(handler, srv, slug: str, config_name: str | None = None) -> None:
    """Returns compact cached audio waveform peaks JSON for instant timeline drawing."""
    from http import HTTPStatus
    try:
        from server_security import resolve_config_in_project_safe
    except ImportError:
        try:
            from work.ui.server_security import resolve_config_in_project_safe
        except ImportError:
            from ui.server_security import resolve_config_in_project_safe

    proj_dir = resolve_project_dir_safe(srv.PROJECTS_DIR, slug)
    if proj_dir is None or not proj_dir.is_dir():
        handler.send_error_json(f"Project '{slug}' not found", status=HTTPStatus.NOT_FOUND)
        return
    cfg_file = resolve_config_in_project_safe(proj_dir, config_name=config_name)
    cfg_data = {}
    if cfg_file and cfg_file.is_file():
        try:
            cfg_data = json.loads(cfg_file.read_text(encoding="utf-8"))
        except Exception:
            cfg_data = {}
    payload = _perf_cache().compute_audio_waveform_peaks(proj_dir, cfg_data, srv.WORKSPACE_ROOT)
    handler.send_json(payload)
