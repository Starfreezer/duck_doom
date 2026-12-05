import duckdb
import os
from pathlib import Path


DB_NAME = "duck_doom.db"

def run_sql(con,path):
    sql = Path(path).read_text(encoding="utf-8")
    con.execute(sql)





if __name__ == "__main__":
    con = duckdb.connect(DB_NAME)
    run_sql(con,"sql/schema.sql")
    run_sql(con,"sql/game_data.sql")
    
    con.execute(
        Path("sql/renderer_helpers.sql").read_text(
            encoding="utf-8"
        )
    )
        
    con.sql("SHOW TABLES").show()
    os.remove(DB_NAME)

    
