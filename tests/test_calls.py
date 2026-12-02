import pytest

from answer_lineage.calls import Refused, check_statement


def test_a_select_passes():
    tree = check_statement("SELECT count(*) FROM maude.mdrfoi WHERE EVENT_TYPE = 'D'")
    assert tree.key == "select"


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO maude.mdrfoi SELECT * FROM maude.mdrfoi",
        "DROP TABLE maude.mdrfoi",
        "SELECT 1; DROP TABLE maude.mdrfoi",
    ],
)
def test_writes_and_extra_statements_are_refused(sql: str):
    with pytest.raises(Refused):
        check_statement(sql)
