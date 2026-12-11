from modelharbor.tiers.paths import is_windows, native_relative, native_root


def test_windows_roots_use_backslashes():
    assert native_root("C:/Users/me/.lmstudio/models") == "C:\\Users\\me\\.lmstudio\\models"
    assert native_root("//nas.example.lan/models-flash/models") == (
        "\\\\nas.example.lan\\models-flash\\models")
    assert native_root(r"\\nas.example.lan\models-flash") == r"\\nas.example.lan\models-flash"


def test_posix_roots_are_left_as_typed():
    assert native_root(" /Users/svc/AI/models ") == "/Users/svc/AI/models"
    assert native_root("/data/odd\\name") == "/data/odd\\name"
    assert not is_windows("/mnt/c:/x")


def test_relative_paths_follow_the_tier():
    assert native_relative("D:\\models", "hf/owner/repo") == "hf\\owner\\repo"
    assert native_relative("/models", "hf/owner/repo") == "hf/owner/repo"
    assert native_relative("D:\\models", "") == ""
