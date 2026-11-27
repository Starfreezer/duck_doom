import duckdb

print("DuckDB version:", duckdb.__version__)

con = duckdb.connect(":memory:")

con.execute("""
    CREATE TABLE linedefs (
        map_id INTEGER,
        id INTEGER,
        PRIMARY KEY (map_id, id)
    )
""")

con.execute("""
    CREATE TABLE segs (
        map_id INTEGER,
        id INTEGER,
        linedef_id INTEGER,
        PRIMARY KEY (map_id, id),
        FOREIGN KEY (map_id, linedef_id)
            REFERENCES linedefs (map_id, id)
    )
""")

con.execute("INSERT INTO linedefs VALUES (1, 0)")
con.execute("INSERT INTO segs VALUES (1, 0, 0)")

con.begin()

try:
    con.execute("DELETE FROM segs WHERE map_id = 1")

    print("Remaining segs:")
    print(con.execute("SELECT * FROM segs").fetchall())

    con.execute("DELETE FROM linedefs WHERE map_id = 1")

    print("Successfully deleted linedefs")

    con.commit()

except Exception as e:
    con.rollback()
    print(e)

finally:
    con.close()
