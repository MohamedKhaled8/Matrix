from quota.service_name import LEGACY_SERVICE, SERVICE, service_name


def test_uses_netrex_once_the_new_unit_exists(tmp_path):
    (tmp_path / "netrex.service").write_text("[Unit]\n")
    assert service_name(str(tmp_path)) == SERVICE == "netrex"


def test_falls_back_to_the_old_name_before_setup_has_run(tmp_path):
    (tmp_path / "quota-gateway.service").write_text("[Unit]\n")
    assert service_name(str(tmp_path)) == LEGACY_SERVICE == "quota-gateway"
