import sqlite3

LEGACY = """0c5d404196b17cfd1a75a814111cfd1c
24fa8287d2e4e39c55c1582bebc56100
2682890892939f90b764fc932d302e64
29b8b27fb20cce62283b1b267a119b45
2ec92eb8ef50e3c46733ed888358a6c2
33635d5e2f735ccc4fc84e78db5eca8b
39dfae951e85f0c9dadd73fa7bfc1ada
6446365d80c64f127d314197d328eaaf
65437fbec9c0b942aade2ea43260188b
802370069d31610f2886efc84b845a1f
83bf6762b7d54f5419bfca40f6e68277
8d334c1af3dd0192dc2d1ab2ed241df9
95fecc00649938ac08c776d9bbee8563
9e0337b68ca29a981b304f2ec4433a3e
b1c979ca78bfd32c78aa6b5ba3e6a161
b3082c3521f83cca2c68e948ba950f62
c2f754fc84673ff1143a24576d032222
dde4679d6ee44ac26e86c6f1e19282d2
f4bab371a3d5e0058178267f48f97e4d
f7b96348d834ff14776bb173719ccb66"""

conn = sqlite3.connect("seen_ids.db")
conn.execute("CREATE TABLE IF NOT EXISTS seen_ids (id TEXT PRIMARY KEY)")
ids = [h.strip() for h in LEGACY.strip().splitlines() if h.strip()]
conn.executemany("INSERT OR IGNORE INTO seen_ids (id) VALUES (?)", [(i,) for i in ids])
conn.commit()
print(f"Migrated {len(ids)} legacy hashes into seen_ids.db")
conn.close()
