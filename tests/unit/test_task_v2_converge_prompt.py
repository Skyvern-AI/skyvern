from skyvern.config import Settings


def test_converge_ships_disabled() -> None:
    assert Settings.model_fields["TASK_V2_CONVERGE_PCT"].default == 0
