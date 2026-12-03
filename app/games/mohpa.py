"""Medal of Honor: Pacific Assault（EA App 版，產品版本 1.2.1.280）修改器定義。

mohpa.exe 為 32 位元、固定基址 0x400000（無 ASLR）。程式碼在磁碟上有 EA 的 .ooa 保護，
位址都是從執行中的記憶體分析得到。玩家是 heap 上的 C++ 物件，經由全域指標取得；
每次讀關卡都會重建，所以每個 tick 都重新解指標。
"""
import struct
import time

from .base import Feature, GameDef

PLAYER_PTR = 0x1826464   # 0x1C26464：Player*（不在關卡中時為 0）
PLAYER_VT = 0xBF6278     # Player 類別的 vtable，用來確認指標有效
WEAPON_VT = 0xBF2F88     # Weapon 類別的 vtable

# Player / Sentient 欄位
HEALTH = 0x1FC           # float 血量
MAX_HEALTH = 0x200       # float 最大血量
FLAGS = 0x208            # 實體旗標；bit 0x8 = godmode（遊戲內建 god_mode 作弊用的就是這個）
FL_GODMODE = 0x8
UNLIMITED_AMMO = 0x5B0   # byte；單人模式下 Sentient 的「無限彈藥」：備用彈不會減少
DEADFLAG = 0x204         # u32；0 = 活著，2 = 已死
TEAM = 0x4B8             # u32；Sentient 陣營（玩家與隊友 1，敵人 0）

# 實體陣列（gentity_t g_entities[]）：每筆 +0x1F0 是該實體的 C++ 物件
G_ENTITIES_PTR = 0x1803B50  # 0x1C03B50：gentity_t*
EDICT_SIZE = 0x24C
EDICT_ENTITY = 0x1F0
MAX_GENTITIES = 1024
ACTOR_VTS = {0xBF57B0, 0xBF5EE0}  # AI 士兵（Actor 及其子類別）的 vtable
TURRET_VT = 0xBFA5D8              # 架設機槍（TurretGun）的 vtable
ENTITY_RESCAN = 1.0               # 秒；實體清單快取時間（新出現的隊友 / 機槍最多 1 秒後生效）

# TurretGun 欄位（彈匣沿用 Weapon 的 W_CLIP / W_CLIP_SIZE）
T_CLIPS = 0xD08          # int；剩餘彈箱數（換彈時扣）
T_CLIPS_MAX = 0xD0C      # int；彈箱上限（ammoclips 事件同時設這兩個）

# Weapon 欄位（[0] 主射擊模式、[1] 次要模式）
W_OWNER = 0x518          # Sentient* 持有者
W_CLIP_SIZE = 0x844      # int[2] 彈匣容量
W_CLIP = 0x84C           # int[2] 彈匣內子彈（Weapon::UseAmmo 在這裡扣）

SLOT_SCAN = (0x600, 0x1000)  # 玩家物件中存放武器指標的範圍（武器欄位、目前武器）
SCAN_CHUNK = 0x100           # 分段讀取：玩家物件可能緊貼分頁結尾，後面不可讀
WEAPON_RESCAN = 1.0          # 秒；武器清單快取時間（撿 / 丟武器後最多 1 秒生效）


def _u32(b, off=0):
    return struct.unpack_from("<I", b, off)[0]


def _guard(fn):
    """heap 物件隨時可能被釋放（換關、讀檔）：讀寫失敗視為「這個 tick 沒有可用的玩家」，不往外拋。
    OSError 若傳到 Session.tick / detect 會被當成遊戲已關閉；遊戲真的關閉時 detect() 的 alive() 會處理。"""
    def wrapper(p, *args):
        try:
            return fn(p, *args)
        except OSError:
            return None
    wrapper.__name__ = fn.__name__
    return wrapper


def _player(p):
    """回傳玩家物件位址；不在關卡中（指標為 0 或無效）時回傳 None。"""
    ptr = p.read_int(PLAYER_PTR) & 0xFFFFFFFF
    if ptr < 0x10000:
        return None
    try:
        return ptr if _u32(p.read_at(ptr, 4)) == PLAYER_VT else None
    except OSError:
        return None


# ---- 武器類別判斷 -----------------------------------------------------------
# 武器有很多子類別（例如可攜式機槍 0xBFB970 是 TurretGun 的子類別，不是 Weapon 本身），
# 子類別的 vtable 大部分槽位與父類別相同：比對槽位重疊數來判斷，每個 vtable 只算一次。
WEAPON_SLOTS = 176       # Weapon vtable 槽數
TURRET_SLOTS = 204       # TurretGun vtable 槽數
WEAPON_MATCH = 130       # 與 Weapon vtable 相同的槽數 ≥ 此值 → 是武器（實測子類別 143–169）
TURRET_MATCH = 180       # 與 TurretGun vtable 相同的槽數 ≥ 此值 → 是機槍家族（有彈箱欄位）
_vt_kind_cache = {}      # (pid, vtable) → (是武器, 是機槍家族)


def _vt_slots(p, vt, n):
    raw = p.read_at(vt, n * 4)
    return struct.unpack(f"<{n}I", raw)


def _vt_kind(p, vt):
    key = (p.pid, vt)
    if key not in _vt_kind_cache:
        weapon = turret = False
        if vt in (WEAPON_VT, TURRET_VT):
            weapon, turret = True, vt == TURRET_VT
        elif 0xBB4000 <= vt < 0xCE8000:  # vtable 都在 .rdata
            try:
                mine = _vt_slots(p, vt, WEAPON_SLOTS)
                weapon = sum(a == b for a, b in zip(mine, _vt_slots(p, WEAPON_VT, WEAPON_SLOTS))) >= WEAPON_MATCH
                if weapon:
                    mine = _vt_slots(p, vt, TURRET_SLOTS)
                    turret = sum(a == b for a, b in zip(mine, _vt_slots(p, TURRET_VT, TURRET_SLOTS))) >= TURRET_MATCH
            except OSError:
                return False, False  # 讀不到就不快取，下次再試
        _vt_kind_cache[key] = (weapon, turret)
    return _vt_kind_cache[key]


def _is_player_weapon(p, w, pl):
    try:
        return _vt_kind(p, _u32(p.read_at(w, 4)))[0] and _u32(p.read_at(w + W_OWNER, 4)) == pl
    except OSError:
        return False


def _is_player_turret(p, w, pl):
    try:
        return _vt_kind(p, _u32(p.read_at(w, 4)))[1] and _u32(p.read_at(w + W_OWNER, 4)) == pl
    except OSError:
        return False


# ---- 無敵 ------------------------------------------------------------------
@_guard
def god_on(p):
    pl = _player(p)
    if not pl:
        return
    flags = _u32(p.read_at(pl + FLAGS, 4))
    if not flags & FL_GODMODE:
        p.write_at(pl + FLAGS, struct.pack("<I", flags | FL_GODMODE))
    hp, hp_max = struct.unpack("<ff", p.read_at(pl + HEALTH, 8))
    if 0 < hp < hp_max <= 100000:  # 開啟前受的傷也補回來，血條保持全滿
        p.write_at(pl + HEALTH, struct.pack("<f", hp_max))


@_guard
def god_off(p):
    pl = _player(p)
    if pl:
        flags = _u32(p.read_at(pl + FLAGS, 4))
        if flags & FL_GODMODE:
            p.write_at(pl + FLAGS, struct.pack("<I", flags & ~FL_GODMODE))


# ---- 實體清單（隊友、架設機槍共用）------------------------------------------------
_entity_cache = {}  # pid → (時間, [(物件位址, vtable)])


def _entities(p):
    """g_entities 中所有 C++ 物件（只取我們關心的 vtable），快取 ENTITY_RESCAN 秒。"""
    hit = _entity_cache.get(p.pid)
    now = time.monotonic()
    if hit and now - hit[0] < ENTITY_RESCAN:
        return hit[1]
    wanted = ACTOR_VTS | {TURRET_VT}
    base = p.read_int(G_ENTITIES_PTR) & 0xFFFFFFFF
    found = []
    if base >= 0x10000:
        step = 64  # 分段讀，避免整塊讀失敗
        for start in range(1, MAX_GENTITIES, step):
            n = min(step, MAX_GENTITIES - start)
            try:
                block = p.read_at(base + start * EDICT_SIZE, n * EDICT_SIZE)
            except OSError:
                break
            for i in range(n):
                a = _u32(block, i * EDICT_SIZE + EDICT_ENTITY)
                if not 0x10000 <= a < 0x80000000:
                    continue
                try:
                    vt = _u32(p.read_at(a, 4))
                except OSError:
                    continue
                if vt in wanted:
                    found.append((a, vt))
    _entity_cache.clear()
    _entity_cache[p.pid] = (now, found)
    return found


# ---- 隊友無敵：與玩家同陣營、活著的 AI 士兵 -------------------------------------
_flagged_allies = set()  # 由我們打開 godmode bit 的隊友（release 時只清這些）


def _actor_ok(p, a, team):
    """還是同陣營、活著的 AI 士兵？（快取的位址可能已被釋放或重用）"""
    try:
        return (_u32(p.read_at(a, 4)) in ACTOR_VTS and _u32(p.read_at(a + TEAM, 4)) == team
                and _u32(p.read_at(a + DEADFLAG, 4)) == 0)
    except OSError:
        return False


def _allies(p, pl):
    team = _u32(p.read_at(pl + TEAM, 4))
    return [a for a, vt in _entities(p) if vt in ACTOR_VTS and a != pl and _actor_ok(p, a, team)]


def _player_turrets(p, pl):
    """玩家的機槍家族武器（擁有者 == 玩家），每次重新確認：
    架設在地上的機槍在實體清單裡；可攜式機槍拿在手上時在玩家的武器欄位裡。"""
    cands = [a for a, vt in _entities(p) if vt == TURRET_VT] + _weapons(p, pl)
    out = []
    for a in dict.fromkeys(cands):  # 去重、保持順序
        if _is_player_turret(p, a, pl):
            out.append(a)
    return out


@_guard
def allies_on(p):
    pl = _player(p)
    if not pl:
        return
    team = _u32(p.read_at(pl + TEAM, 4))
    for a in _allies(p, pl):
        if not _actor_ok(p, a, team):
            continue
        try:
            flags = _u32(p.read_at(a + FLAGS, 4))
            if not flags & FL_GODMODE:
                p.write_at(a + FLAGS, struct.pack("<I", flags | FL_GODMODE))
                _flagged_allies.add(a)
            hp, hp_max = struct.unpack("<ff", p.read_at(a + HEALTH, 8))
            if 0 < hp < hp_max <= 100000:
                p.write_at(a + HEALTH, struct.pack("<f", hp_max))
        except OSError:
            continue


@_guard
def allies_off(p):
    flagged = list(_flagged_allies)
    _flagged_allies.clear()
    for a in flagged:
        try:
            if _u32(p.read_at(a, 4)) not in ACTOR_VTS:  # 已被釋放或重用，不要動
                continue
            flags = _u32(p.read_at(a + FLAGS, 4))
            if flags & FL_GODMODE:
                p.write_at(a + FLAGS, struct.pack("<I", flags & ~FL_GODMODE))
        except OSError:
            continue


# ---- 無須裝彈：玩家持有的武器彈匣保持全滿 -------------------------------------
_weapon_cache = {}  # (pid, player) → (時間, [武器位址])


def _read_slots(p, pl):
    """分段讀取玩家物件的武器欄位區，遇到不可讀的分頁就停在那裡。"""
    lo, hi = SLOT_SCAN
    out = b""
    for off in range(lo, hi, SCAN_CHUNK):
        try:
            out += p.read_at(pl + off, SCAN_CHUNK)
        except OSError:
            break
    return out


def _weapons(p, pl):
    key = (p.pid, pl)
    hit = _weapon_cache.get(key)
    now = time.monotonic()
    if hit and now - hit[0] < WEAPON_RESCAN:
        return hit[1]
    block = _read_slots(p, pl)
    found = [q for q in sorted({_u32(block, i) for i in range(0, len(block) - 3, 4)})
             if 0x10000 <= q < 0x80000000 and _is_player_weapon(p, q, pl)]
    _weapon_cache.clear()  # 只保留目前這位玩家
    _weapon_cache[key] = (now, found)
    return found


def _fill_clip(p, w):
    size0, size1, clip0, clip1 = struct.unpack("<4i", p.read_at(w + W_CLIP_SIZE, 0x10))
    for i, (size, clip) in enumerate(((size0, clip0), (size1, clip1))):
        if 0 < size <= 1000 and clip < size:
            p.write_at(w + W_CLIP + 4 * i, struct.pack("<i", size))


@_guard
def refill_clips(p):
    pl = _player(p)
    if not pl:
        return
    for w in _weapons(p, pl):
        # 快取最多 1 秒；換關後同一位址可能已是別的物件，寫入前每次重新確認
        if not _is_player_weapon(p, w, pl):
            _weapon_cache.clear()
            continue
        try:
            _fill_clip(p, w)
        except OSError:
            continue
    for t in _player_turrets(p, pl):  # 架設機槍：只補玩家在用的，AI 的機槍不動
        try:
            _fill_clip(p, t)
        except OSError:
            continue


# ---- 無限備彈：遊戲內建的 Sentient 無限彈藥旗標 + 架設機槍的彈箱 --------------------
@_guard
def reserve_on(p):
    pl = _player(p)
    if not pl:
        return
    if p.read_at(pl + UNLIMITED_AMMO, 1) != b"\x01":
        p.write_at(pl + UNLIMITED_AMMO, b"\x01")
    for t in _player_turrets(p, pl):
        try:
            clips, clips_max = struct.unpack("<ii", p.read_at(t + T_CLIPS, 8))
            if 0 < clips_max <= 100 and clips < clips_max:
                p.write_at(t + T_CLIPS, struct.pack("<i", clips_max))
        except OSError:
            continue


@_guard
def reserve_off(p):
    pl = _player(p)
    if pl and p.read_at(pl + UNLIMITED_AMMO, 1) != b"\x00":
        p.write_at(pl + UNLIMITED_AMMO, b"\x00")


NOT_IN_LEVEL = {"狀態": "不在關卡中（主選單或讀取中）"}


def read_status(p):
    try:
        pl = _player(p)
        if not pl:
            return NOT_IN_LEVEL
        hp, hp_max = struct.unpack("<ff", p.read_at(pl + HEALTH, 8))
        god = _u32(p.read_at(pl + FLAGS, 4)) & FL_GODMODE
        unlimited = p.read_at(pl + UNLIMITED_AMMO, 1) == b"\x01"
    except OSError:
        return NOT_IN_LEVEL
    clips = []
    for w in _weapons(p, pl):
        try:
            size, _, clip, _ = struct.unpack("<4i", p.read_at(w + W_CLIP_SIZE, 0x10))
            clips.append(f"{clip}/{size}")
        except OSError:
            continue
    mates = []
    for a in _allies(p, pl):
        try:
            hp_a = struct.unpack("<f", p.read_at(a + HEALTH, 4))[0]
            god_a = _u32(p.read_at(a + FLAGS, 4)) & FL_GODMODE
            mates.append(f"{hp_a:.0f}" + ("*" if god_a else ""))
        except OSError:
            continue
    turrets = []
    for t in _player_turrets(p, pl):
        try:
            size, _, clip, _ = struct.unpack("<4i", p.read_at(t + W_CLIP_SIZE, 0x10))
            boxes, boxes_max = struct.unpack("<ii", p.read_at(t + T_CLIPS, 8))
            turrets.append(f"{clip}/{size}（彈箱 {boxes}/{boxes_max}）")
        except OSError:
            continue
    return {
        "血量": f"{hp:.0f} / {hp_max:.0f}" + ("（無敵）" if god else ""),
        "備彈": "無限" if unlimited else "一般",
        "彈匣": "  ".join(clips) if clips else "—",
        "架設機槍": "  ".join(turrets) if turrets else "—",
        "隊友": (f"{len(mates)} 人存活：" + "  ".join(mates) + "（* = 無敵）") if mates else "—",
    }


GAME = GameDef(
    id="mohpa",
    name="Medal of Honor: Pacific Assault",
    exe="mohpa.exe",
    steam_appid=None,
    ea_offer="Origin.SFT.50.0000157",
    ea_content="1019521",
    version_label="1.2.1.280",
    exe_size=9729968,
    tagline="二戰太平洋戰場第一人稱射擊（單人戰役）。",
    features=[
        Feature("god", "無限血量", "開啟遊戲內建的無敵模式，並把血量補滿。", (0x76, "F7"), god_on, god_off),
        Feature("noreload", "無須裝彈", "身上武器與正在用的架設機槍，彈匣保持全滿，不用換彈匣。",
                (0x77, "F8"), refill_clips),
        Feature("reserve", "無限備彈", "彈匣照常消耗、需要換彈，但身上的備用子彈、手榴彈與架設機槍的彈箱不會減少。",
                (0x78, "F9"), reserve_on, reserve_off),
        Feature("allies", "隊友無限血量", "同陣營、還活著的隊友開啟無敵並補滿血量（已陣亡或劇情安排的死亡無法挽回）。",
                (0x2D, "Ins"), allies_on, allies_off),
    ],
    read_status=read_status,
    master_key=(0x75, "F6"),
)
