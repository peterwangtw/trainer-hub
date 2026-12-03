"""讀取本機 EA App（EA Desktop）已安裝的遊戲與封面圖片（唯讀）。

資料來源：
  - 已安裝清單：%ProgramData%\\EA Desktop\\InstallData\\<遊戲>\\base-<offerId>\\
  - 安裝路徑 / 顯示名稱：HKLM\\SOFTWARE\\WOW6432Node\\EA Games\\<遊戲>（Install Dir、DisplayName）
  - 封面：%LOCALAPPDATA%\\Electronic Arts\\EA Desktop\\SplashArtwork\\
      sha256(offerId).alias 的內容是圖片雜湊 → <雜湊>-hero.jpg（橫幅）/ <雜湊>-logo.png
EA App 只快取開過的遊戲頁面的圖片，沒有直式封面，卡片用橫幅裁切。
"""
import glob
import hashlib
import os

try:
    import winreg
except ImportError:  # pragma: no cover
    winreg = None

KEY_PREFIX = "ea:"
_REG_ROOTS = (r"SOFTWARE\WOW6432Node\EA Games", r"SOFTWARE\EA Games")


def _program_data():
    return os.environ.get("ProgramData") or r"C:\ProgramData"


def _install_data():
    return os.path.join(_program_data(), "EA Desktop", "InstallData")


def _art_dir():
    local = os.environ.get("LOCALAPPDATA")
    return os.path.join(local, "Electronic Arts", "EA Desktop", "SplashArtwork") if local else None


def key_for(offer_id):
    return KEY_PREFIX + offer_id


def _registry(name):
    """回傳 (安裝路徑, 顯示名稱)；找不到時為 None。"""
    if not winreg:
        return None, None
    for root in _REG_ROOTS:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"{root}\{name}") as k:
                def get(v):
                    try:
                        return winreg.QueryValueEx(k, v)[0]
                    except OSError:
                        return None
                d = get("Install Dir")
                return (os.path.normpath(d) if d else None), get("DisplayName")
        except OSError:
            continue
    return None, None


def is_installed():
    """這台電腦上有沒有 EA App（以 InstallData 資料夾判斷）。"""
    return os.path.isdir(os.path.join(_program_data(), "EA Desktop"))


def installed_games():
    """{key: {"appid": key, "name", "dir", "offer", "store": "EA App"}}"""
    games = {}
    for base in glob.glob(os.path.join(_install_data(), "*", "base-*")):
        folder = os.path.basename(os.path.dirname(base))
        offer = os.path.basename(base)[len("base-"):]
        d, display = _registry(folder)
        if d and not os.path.isdir(d):
            d = None
        name = (display or folder).replace("\u2122", "").replace("(TM)", "").strip()
        k = key_for(offer)
        games[k] = {"appid": k, "name": name, "dir": d or "", "offer": offer, "store": "EA App"}
    return games


def install_dir(offer_id):
    for info in installed_games().values():
        if info["offer"] == offer_id:
            return info["dir"] or None
    return None


def find_art(offer_id, kind):
    """kind：hero（橫幅）或 logo。"""
    art = _art_dir()
    if not art or kind not in ("hero", "logo"):
        return None
    alias = os.path.join(art, hashlib.sha256(offer_id.encode("utf-8")).hexdigest() + ".alias")
    try:
        target = open(alias, encoding="ascii", errors="ignore").read().strip()
    except OSError:
        return None
    if not target or not all(c in "0123456789abcdef" for c in target.lower()):
        return None
    path = os.path.join(art, f"{target}-{kind}.{'jpg' if kind == 'hero' else 'png'}")
    return path if os.path.isfile(path) else None


def summary():
    """設定視窗用的說明文字。"""
    if not is_installed():
        return "這台電腦上找不到 EA App"
    n = len(installed_games())
    return f"{_install_data()}　·　{n} 款遊戲"
