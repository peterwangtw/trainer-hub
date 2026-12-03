"""讀取本機 EA App（EA Desktop）已安裝的遊戲與封面圖片（唯讀）。

資料來源：
  - 自動偵測：%ProgramData%\\EA Desktop\\InstallData\\<遊戲>\\base-<offerId>\\
    安裝路徑 / 顯示名稱：HKLM\\SOFTWARE\\WOW6432Node\\EA Games\\<遊戲>（Install Dir、DisplayName）
  - 自訂路徑：遊戲資料夾（含 __Installer\\installerdata.xml），或其上層的遊戲庫資料夾；
    installerdata.xml 提供遊戲名稱與 contentID
  - 封面：%LOCALAPPDATA%\\Electronic Arts\\EA Desktop\\SplashArtwork\\
    sha256(offerId 或 contentID).alias 的內容是圖片雜湊 → <雜湊>-hero.jpg（橫幅）/ <雜湊>-logo.png
EA App 只快取開過的遊戲頁面的圖片，沒有直式封面，卡片用橫幅裁切。
"""
import glob
import hashlib
import html
import os
import re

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


def _clean_name(name):
    return name.replace("\u2122", "").replace("(TM)", "").strip()


def normalize(path):
    return os.path.normpath(os.path.expandvars(path.strip().strip('"')))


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
    """這台電腦上有沒有 EA App（以 ProgramData 資料夾判斷）。"""
    return os.path.isdir(os.path.join(_program_data(), "EA Desktop"))


def read_installer(game_dir):
    """讀遊戲資料夾的 __Installer\\installerdata.xml，回傳 (名稱, contentID) 或 None。"""
    # runtime 不含 xml / pyexpat（見 build_runtime.py EXCLUDES），格式固定，用正規表示式取兩個欄位
    xml = os.path.join(game_dir, "__Installer", "installerdata.xml")
    if not os.path.isfile(xml):
        return None
    try:
        text = open(xml, encoding="utf-8", errors="ignore").read()
    except OSError:
        return None
    titles = {loc: html.unescape(t).strip()
              for loc, t in re.findall(r'<gameTitle\s+locale="([^"]*)"\s*>([^<]*)</gameTitle>', text)}
    name = titles.get("en_US") or next((v for v in titles.values() if v), "") or os.path.basename(game_dir)
    cids = re.findall(r"<contentID>\s*([^<\s]+)\s*</contentID>", text)
    # 一款遊戲可能有多個 contentID（DLC、試玩版…）；取第一個在 EA App 有封面快取的
    cid = next((c for c in cids if find_art(c, "hero")), cids[0] if cids else None)
    return _clean_name(name), cid


def folder_games(path):
    """自訂路徑本身是遊戲資料夾，或其子資料夾是遊戲資料夾。回傳 [(資料夾, 名稱, contentID)]。"""
    p = normalize(path)
    info = read_installer(p)
    if info:
        return [(p, *info)]
    out = []
    try:
        subs = sorted(os.listdir(p))
    except OSError:
        return out
    for name in subs:
        d = os.path.join(p, name)
        info = read_installer(d) if os.path.isdir(d) else None
        if info:
            out.append((d, *info))
    return out


def inspect(path):
    """檢查設定視窗裡輸入的路徑，回傳 (是否有效, 說明文字)。"""
    if not path.strip():
        return False, "請輸入或選擇資料夾"
    p = normalize(path)
    if not os.path.isdir(p):
        return False, "資料夾不存在"
    games = folder_games(p)
    if not games:
        return False, "找不到 EA 遊戲（沒有 __Installer\\installerdata.xml）"
    if len(games) == 1 and games[0][0] == p:
        return True, f"EA 遊戲資料夾：{games[0][1]}"
    return True, f"EA 遊戲庫資料夾，{len(games)} 款遊戲"


def installed_games(custom_paths=(), autodetect=True, known=None):
    """{key: {"appid": key, "name", "dir", "offer", "store": "EA App"}}

    offer 是找封面用的 id（offerId 或 contentID）。known = {contentID: 已支援遊戲的 key}，
    讓自訂路徑找到的已支援遊戲對應到同一張卡片。"""
    known = known or {}
    games, seen_dirs = {}, set()
    if autodetect:
        for base in glob.glob(os.path.join(_install_data(), "*", "base-*")):
            folder = os.path.basename(os.path.dirname(base))
            offer = os.path.basename(base)[len("base-"):]
            d, display = _registry(folder)
            if d and not os.path.isdir(d):
                d = None
            k = key_for(offer)
            games[k] = {"appid": k, "name": _clean_name(display or folder), "dir": d or "",
                        "offer": offer, "store": "EA App"}
            if d:
                seen_dirs.add(d.lower())
    for path in custom_paths:
        for d, name, cid in folder_games(path):
            if d.lower() in seen_dirs:
                continue  # 自動偵測已經列出這款
            seen_dirs.add(d.lower())
            k = known.get(cid) or key_for(cid or d)
            games[k] = {"appid": k, "name": name, "dir": d, "offer": cid, "store": "EA App"}
    return games


def find_art(offer_id, kind):
    """kind：hero（橫幅）或 logo。offer_id 可以是 offerId 或 contentID。"""
    art = _art_dir()
    if not art or not offer_id or kind not in ("hero", "logo"):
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
    """設定視窗「自動偵測」那一列的說明文字。"""
    if not is_installed():
        return "這台電腦上找不到 EA App"
    return f"{_install_data()}　·　{len(installed_games())} 款遊戲"
