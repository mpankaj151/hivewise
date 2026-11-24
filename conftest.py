import pytest

pytest.register_assert_rewrite("hivewise_core.testing.contract")
pytest.register_assert_rewrite("hivewise_core.testing.scope_leaks")
pytest.register_assert_rewrite("hivewise_core.testing.erasure")
pytest.register_assert_rewrite("hivewise_core.testing.portability")
