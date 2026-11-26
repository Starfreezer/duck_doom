def test_map_imported(con):
    result = con.execute(
        "SELECT name FROM maps"
    ).fetchall()

    assert result == [("E1M1",)]


def test_vertexes_exist(con):
    count = con.execute(
        "SELECT COUNT(*) FROM vertexes"
    ).fetchone()[0]

    assert count > 0
