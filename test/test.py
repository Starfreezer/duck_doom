import duckdb
from pathlib import Path

con = duckdb.connect("duck_doom_test.db")

con.execute(Path("sql/schema.sql").read_text())
con.execute(Path("sql/game_data.sql").read_text())


con.close()
