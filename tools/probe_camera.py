# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "opencv-python",
#   "numpy",
#   "cv2-enumerate-cameras",
#   "winrt-runtime; sys_platform == 'win32'",
#   "winrt-Windows.Foundation; sys_platform == 'win32'",
#   "winrt-Windows.Foundation.Collections; sys_platform == 'win32'",
#   "winrt-Windows.Devices.Enumeration; sys_platform == 'win32'",
#   "winrt-Windows.Media.Capture; sys_platform == 'win32'",
#   "winrt-Windows.Media.Devices; sys_platform == 'win32'",
#   "winrt-Windows.Media.MediaProperties; sys_platform == 'win32'",
#   "winrt-Windows.Storage.Streams; sys_platform == 'win32'",
# ]
# ///
"""iOCHOW S5 撮影経路の検証スクリプト

調べること:
  A. OpenCV (DirectShow / Media Foundation) の動画ストリームで、何画素まで取れるか
  B. Windows の写真用ストリーム (カメラアプリと同じ MediaCapture API) で、何画素まで取れるか

実行方法（どちらか）:
  uv run probe_camera.py
  py -m pip install opencv-python numpy cv2-enumerate-cameras winrt-runtime winrt-Windows.Foundation
      winrt-Windows.Foundation.Collections winrt-Windows.Devices.Enumeration winrt-Windows.Media.Capture
      winrt-Windows.Media.Devices winrt-Windows.Media.MediaProperties winrt-Windows.Storage.Streams
  py probe_camera.py

オプション:
  --only 文字列   名前にこの文字列を含むカメラだけを調べる（例: --only USB）
  --skip-opencv   A を飛ばす
  --skip-winrt    B を飛ばす

結果は、このファイルと同じ場所の s5_probe_out フォルダに出ます（report.txt と試し撮りの JPEG）。
実行前に、Windows の「カメラ」アプリなど、カメラを使うアプリは閉じてください。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import platform
import sys
import time
import traceback
from pathlib import Path

# MSMF バックエンドでカメラを開くのに数十秒かかる問題を避ける（cv2 の import より前に必要）
os.environ.setdefault("OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS", "0")

import cv2  # noqa: E402
import numpy as np  # noqa: E402

OUT_DIR = Path(__file__).resolve().parent / "s5_probe_out"

# カメラアプリの「写真の画質」に出ていた解像度（大きい順に一部）
LADDER = [(4912, 3680), (4160, 3120), (3264, 2448), (1920, 1080)]
WARMUP_FRAMES = 6  # 露出とピントが落ち着くまで捨てるフレーム数
MAX_INDEX_FALLBACK = 4  # カメラ名を取得できなかったときに試す番号の上限

_lines: list[str] = []


def log(msg: str = "") -> None:
    _lines.append(msg)
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:
        print(msg.encode("ascii", "replace").decode(), flush=True)


def save_report() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "report.txt").write_text("\n".join(_lines) + "\n", encoding="utf-8")


def fourcc_to_str(value: float) -> str:
    v = int(value)
    if v <= 0:
        return "?"
    chars = "".join(chr((v >> (8 * i)) & 0xFF) for i in range(4))
    return chars if chars.isprintable() else hex(v)


def sharpness(img: np.ndarray) -> float:
    """中央部のラプラシアン分散。大きいほどくっきり。同じ被写体どうしの比較用。"""
    h, w = img.shape[:2]
    crop = img[h // 4 : h * 3 // 4, w // 4 : w * 3 // 4]
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def safe_name(text: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in text)[:40] or "camera"


# ---------------------------------------------------------------- A. OpenCV


def list_opencv_cameras(backend: int) -> list[tuple[int, str]]:
    """(番号, 名前) の一覧。名前を取れなければ番号を総当たりする。"""
    try:
        from cv2_enumerate_cameras import enumerate_cameras

        cams = [(c.index, c.name or f"camera{c.index}") for c in enumerate_cameras(backend)]
        if cams:
            return cams
    except Exception as e:  # ライブラリがない・対応外など
        log(f"  （カメラ名の取得に失敗: {type(e).__name__}: {e} → 番号を総当たりします）")
    return [(i, f"camera{i}") for i in range(MAX_INDEX_FALLBACK)]


def try_capture(index: int, backend: int, want: tuple[int, int], use_mjpg: bool):
    """1 回開いて設定し、数フレーム読んで最後の 1 枚を返す。"""
    info: dict = {"opened": False}
    cap = cv2.VideoCapture(index, backend)
    try:
        if not cap.isOpened():
            return info, None
        info["opened"] = True
        if use_mjpg:
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, want[0])
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, want[1])
        if use_mjpg:  # ドライバーによっては解像度のあとに指定しないと効かない
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))

        frame = None
        t0 = time.perf_counter()
        got = 0
        for _ in range(WARMUP_FRAMES):
            ok, f = cap.read()
            if ok and f is not None and f.size:
                frame = f
                got += 1
            if time.perf_counter() - t0 > 25:  # 低フレームレートでも待ちすぎない
                break
        elapsed = time.perf_counter() - t0
        info["frames"] = got
        info["measured_fps"] = got / elapsed if elapsed > 0 and got else 0.0
        info["fourcc"] = fourcc_to_str(cap.get(cv2.CAP_PROP_FOURCC))
        info["reported_fps"] = cap.get(cv2.CAP_PROP_FPS)
        info["autofocus"] = cap.get(cv2.CAP_PROP_AUTOFOCUS)
        return info, frame
    finally:
        cap.release()


def probe_opencv(only: str | None) -> dict[str, tuple[int, int]]:
    """カメラ名 → OpenCV で実際に取れた最大解像度"""
    best: dict[str, tuple[int, int]] = {}
    backends = [("DSHOW", cv2.CAP_DSHOW), ("MSMF", cv2.CAP_MSMF)]
    if platform.system() != "Windows":
        backends = [("ANY", cv2.CAP_ANY)]
    saved: set[tuple[str, int, int]] = set()

    for bname, backend in backends:
        log(f"\n[A] OpenCV / {bname}")
        cams = list_opencv_cameras(backend)
        for index, name in cams:
            if only and only.lower() not in name.lower():
                continue
            log(f"  カメラ {index}: {name}")
            opened_once = False
            for use_mjpg in (True, False):
                for want in LADDER:
                    label = "MJPG" if use_mjpg else "既定"
                    try:
                        info, frame = try_capture(index, backend, want, use_mjpg)
                    except Exception as e:
                        log(f"    要求 {want[0]}x{want[1]} {label}: 例外 {type(e).__name__}: {e}")
                        continue
                    if not info["opened"]:
                        log(f"    要求 {want[0]}x{want[1]} {label}: 開けませんでした")
                        break
                    opened_once = True
                    if frame is None:
                        log(f"    要求 {want[0]}x{want[1]} {label}: フレームを取得できませんでした")
                        continue
                    h, w = frame.shape[:2]
                    hit = "一致" if (w, h) == want else "不一致"
                    log(
                        f"    要求 {want[0]}x{want[1]} {label}: 実際 {w}x{h}（{hit}） "
                        f"形式={info['fourcc']} 実測 {info['measured_fps']:.1f}fps "
                        f"鮮鋭度={sharpness(frame):.0f} 明るさ={frame.mean():.0f}"
                    )
                    if w * h > best.get(name, (0, 0))[0] * best.get(name, (0, 0))[1]:
                        best[name] = (w, h)
                    key = (name, w, h)
                    if key not in saved:
                        saved.add(key)
                        path = OUT_DIR / f"opencv_{safe_name(name)}_{w}x{h}.jpg"
                        # cv2.imwrite は Windows で日本語を含むパスに書けないことがあるため、自前で書き出す
                        ok, enc = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 95])
                        if ok:
                            path.write_bytes(enc.tobytes())
                            log(f"      → 保存: {path.name}")
                if not opened_once:
                    break
    return best


# ---------------------------------------------------------------- B. WinRT 写真ストリーム


def describe_props(p) -> tuple[str, int, int, str]:
    """(subtype, width, height, 追加情報)"""
    from winrt.windows.media.mediaproperties import ImageEncodingProperties, VideoEncodingProperties

    try:
        v = p.as_(VideoEncodingProperties)
        fr = v.frame_rate
        fps = fr.numerator / fr.denominator if fr.denominator else 0
        return v.subtype, int(v.width), int(v.height), f"{fps:.0f}fps"
    except Exception:
        pass
    try:
        i = p.as_(ImageEncodingProperties)
        return i.subtype, int(i.width), int(i.height), "静止画"
    except Exception:
        return getattr(p, "subtype", "?"), 0, 0, "?"


async def probe_winrt(only: str | None) -> dict[str, tuple[int, int]]:
    """カメラ名 → 写真ストリームで実際に撮れた解像度"""
    from winrt.windows.devices.enumeration import DeviceClass, DeviceInformation
    from winrt.windows.media.capture import (
        MediaCapture,
        MediaCaptureInitializationSettings,
        MediaStreamType,
        StreamingCaptureMode,
    )
    from winrt.windows.media.mediaproperties import ImageEncodingProperties
    from winrt.windows.storage.streams import DataReader, InMemoryRandomAccessStream

    result: dict[str, tuple[int, int]] = {}
    find_all = getattr(DeviceInformation, "find_all_async_device_class", None) or DeviceInformation.find_all_async
    devices = await find_all(DeviceClass.VIDEO_CAPTURE)
    log(f"\n[B] Windows 写真ストリーム (MediaCapture): カメラ {len(devices)} 台")

    for dev in devices:
        name = dev.name
        if only and only.lower() not in name.lower():
            continue
        log(f"  カメラ: {name}")
        mc = MediaCapture()
        try:
            settings = MediaCaptureInitializationSettings()
            settings.video_device_id = dev.id
            settings.streaming_capture_mode = StreamingCaptureMode.VIDEO
            init = getattr(mc, "initialize_with_settings_async", None) or mc.initialize_async
            await init(settings)

            try:
                ch = mc.media_capture_settings.video_device_characteristic
                log(f"    ストリーム構成: {getattr(ch, 'name', ch)}")
            except Exception as e:
                log(f"    ストリーム構成: 取得失敗 ({e})")

            ctrl = mc.video_device_controller
            photo_candidates = []
            for label, st in (
                ("プレビュー", MediaStreamType.VIDEO_PREVIEW),
                ("録画", MediaStreamType.VIDEO_RECORD),
                ("写真", MediaStreamType.PHOTO),
            ):
                try:
                    props = list(ctrl.get_available_media_stream_properties(st))
                except Exception as e:
                    log(f"    {label}: 一覧取得失敗 ({type(e).__name__}: {e})")
                    continue
                seen = []
                for p in props:
                    d = describe_props(p)
                    if d not in seen:
                        seen.append(d)
                    if st == MediaStreamType.PHOTO:
                        photo_candidates.append((d, p))
                seen.sort(key=lambda d: (-d[1] * d[2], d[0]))
                text = ", ".join(f"{d[1]}x{d[2]} {d[0]} {d[3]}" for d in seen) or "なし"
                log(f"    {label}の形式: {text}")

            if not photo_candidates:
                log("    写真ストリームの形式がないため、撮影を省略します")
                continue

            # 画素数が最大のもの。同じなら MJPG / JPEG を優先（USB 2.0 でも転送できるため）
            def rank(item):
                d = item[0]
                return (d[1] * d[2], 1 if d[0].upper() in ("MJPG", "JPEG") else 0)

            (subtype, w, h, _), best_prop = max(photo_candidates, key=rank)
            log(f"    写真を {w}x{h} {subtype} に設定して撮影します")
            await ctrl.set_media_stream_properties_async(MediaStreamType.PHOTO, best_prop)

            data = b""
            for shot in range(3):  # 1 枚目は露出が合っていないことがあるので 3 枚撮って最後を使う
                stream = InMemoryRandomAccessStream()
                t0 = time.perf_counter()
                await mc.capture_photo_to_stream_async(ImageEncodingProperties.create_jpeg(), stream)
                dt = time.perf_counter() - t0
                size = int(stream.size)
                reader = DataReader(stream.get_input_stream_at(0))
                await reader.load_async(size)
                buf = bytearray(size)
                reader.read_bytes(buf)
                data = bytes(buf)
                log(f"      {shot + 1} 枚目: {size / 1e6:.1f} MB, {dt:.1f} 秒")
                await asyncio.sleep(0.7)

            img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
            if img is None:
                log("    撮影データを画像として読めませんでした")
                continue
            ih, iw = img.shape[:2]
            path = OUT_DIR / f"winrt_{safe_name(name)}_{iw}x{ih}.jpg"
            path.write_bytes(data)
            result[name] = (iw, ih)
            log(f"    実際の画像: {iw}x{ih} 鮮鋭度={sharpness(img):.0f} 明るさ={img.mean():.0f}")
            log(f"      → 保存: {path.name}")
        except Exception as e:
            log(f"    失敗: {type(e).__name__}: {e}")
            log("    " + traceback.format_exc().replace("\n", "\n    "))
        finally:
            try:
                mc.close()
            except Exception:
                pass
    return result


# ---------------------------------------------------------------- main


def main() -> int:
    ap = argparse.ArgumentParser(description="iOCHOW S5 撮影経路の検証")
    ap.add_argument("--only", help="名前にこの文字列を含むカメラだけを調べる")
    ap.add_argument("--skip-opencv", action="store_true")
    ap.add_argument("--skip-winrt", action="store_true")
    args = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    log("iOCHOW S5 撮影経路の検証")
    log(f"日時: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    log(f"OS: {platform.platform()} / Python {platform.python_version()} / OpenCV {cv2.__version__}")

    cv_best: dict[str, tuple[int, int]] = {}
    rt_best: dict[str, tuple[int, int]] = {}

    if not args.skip_opencv:
        try:
            cv_best = probe_opencv(args.only)
        except Exception:
            log("[A] で予期しないエラー:\n" + traceback.format_exc())
        save_report()

    if not args.skip_winrt:
        if platform.system() != "Windows":
            log("\n[B] Windows 以外のため省略")
        else:
            try:
                rt_best = asyncio.run(probe_winrt(args.only))
            except ImportError as e:
                log(f"\n[B] winrt パッケージがないため省略（{e}）")
            except Exception:
                log("\n[B] で予期しないエラー:\n" + traceback.format_exc())

    log("\n===== まとめ =====")
    names = sorted(set(cv_best) | set(rt_best))
    if not names:
        log("撮影できたカメラがありませんでした。カメラアプリを閉じているか、接続を確認してください。")
    for n in names:
        a = cv_best.get(n)
        b = rt_best.get(n)
        log(f"{n}")
        log(f"  A. OpenCV の最大    : {f'{a[0]}x{a[1]}（{a[0] * a[1] / 1e6:.1f}MP）' if a else '結果なし'}")
        log(f"  B. 写真ストリーム   : {f'{b[0]}x{b[1]}（{b[0] * b[1] / 1e6:.1f}MP）' if b else '結果なし'}")
    log("※ A と B でカメラ名の表記が違う場合は、別の行に分かれて表示されます。")
    log(f"\n結果の保存先: {OUT_DIR}")
    save_report()
    return 0


if __name__ == "__main__":
    sys.exit(main())
