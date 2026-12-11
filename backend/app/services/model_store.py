"""模型檔下載與暖機：`flask --app wsgi ml-download` 的實際邏輯。"""
import hashlib
import os
import urllib.request

# 微信開源的 QR CNN 偵測＋超解析模型；MD5 是 OpenCV 官方 CMake 釘的值
WECHAT_BASE_URL = (
    "https://raw.githubusercontent.com/WeChatCV/opencv_3rdparty/"
    "a8b69ccc738421293254aec5ddb38bd523503252"
)
WECHAT_MODELS: dict[str, tuple[str, str]] = {
    # 檔名: (下載路徑, MD5)
    "detect.prototxt": ("detect.prototxt", "6fb4976b32695f9f5c6305c19f12537d"),
    "detect.caffemodel": ("detect.caffemodel", "238e2b2d6f3c18d6c3a30de0c31e23cf"),
    "sr.prototxt": ("sr.prototxt", "69db99927a70df953b471daaba03fbef"),
    "sr.caffemodel": ("sr.caffemodel", "cbfcd60361a73beb8c583eea7e8e6664"),
}


class ModelDownloadError(Exception):
    """模型檔下載或驗證失敗。"""


def _fetch(url: str, timeout: float = 60.0) -> bytes:
    """下載一個 URL 的內容（測試會 monkeypatch 這個函式，不真的連網）。"""
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.read()


def _md5(path: str) -> str:
    digest = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_wechat_models(model_dir: str) -> list[str]:
    """確保 4 個微信模型檔都在 model_dir/wechat_qrcode/ 底下；回傳本次下載的檔名。

    已存在且 MD5 正確就跳過；存在但 MD5 不符就刪掉並報錯（不下載覆蓋）。
    下載先寫到暫存檔，驗證通過才改名。
    """
    folder = os.path.join(model_dir, "wechat_qrcode")
    os.makedirs(folder, exist_ok=True)

    downloaded = []
    for name, (path, md5) in WECHAT_MODELS.items():
        target = os.path.join(folder, name)
        if os.path.isfile(target):
            actual = _md5(target)
            if actual == md5:
                continue
            os.remove(target)
            raise ModelDownloadError(f"{name} 已存在但 MD5 不符（{actual}），已刪除，請重新下載")

        tmp = target + ".tmp"
        try:
            data = _fetch(f"{WECHAT_BASE_URL}/{path}")
            with open(tmp, "wb") as f:
                f.write(data)
            if _md5(tmp) != md5:
                raise ModelDownloadError(f"{name} 下載後 MD5 驗證失敗")
            os.replace(tmp, target)
        finally:
            if os.path.isfile(tmp):
                os.remove(tmp)
        downloaded.append(name)
    return downloaded


def download_all_models(app) -> None:
    """ml-download 的主流程：下載微信模型 → 暖機 OCR 引擎 → 暖機分類模型。

    每一步印出成功或失敗原因，某一步失敗不影響其他步驟。
    """
    with app.app_context():
        model_dir = app.config["ML_MODEL_DIR"]

        try:
            downloaded = ensure_wechat_models(model_dir)
            if downloaded:
                print(f"微信 QR 模型已下載：{'、'.join(downloaded)}")
            else:
                print("微信 QR 模型已存在，跳過下載")
        except Exception as exc:  # noqa: BLE001
            print(f"微信 QR 模型下載失敗：{exc}")

        try:
            from app.services.invoice_ocr import warm_up as ocr_warm_up

            print(f"RapidOCR 引擎已就緒（{ocr_warm_up()}）")
        except Exception as exc:  # noqa: BLE001
            print(f"RapidOCR 引擎初始化失敗：{exc}")

        if not app.config.get("CATEGORIZER_MODEL"):
            print("分類句向量模型未設定（CATEGORIZER_MODEL 是空字串），跳過")
        else:
            try:
                from app.services.categorizer import warm_up as categorizer_warm_up

                if categorizer_warm_up():
                    print(f"分類句向量模型已就緒（{app.config['CATEGORIZER_MODEL']}）")
                else:
                    print("分類句向量模型載入失敗（詳情見 log）")
            except Exception as exc:  # noqa: BLE001
                print(f"分類句向量模型初始化失敗：{exc}")
