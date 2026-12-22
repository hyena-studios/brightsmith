"""get_catalog under concurrent first use."""


def test_concurrent_first_get_catalog_returns_one_catalog(tmp_path):
    """MCP tool calls now run on threads: concurrent first use of a new catalog
    must not race PyIceberg's SQLite table creation."""
    from concurrent.futures import ThreadPoolExecutor

    from brightsmith.infra import iceberg_setup

    iceberg_setup.reset_catalog_cache()
    try:
        with ThreadPoolExecutor(16) as pool:
            catalogs = list(pool.map(
                lambda _: iceberg_setup.get_catalog(tmp_path / "wh", tmp_path / "cat" / "catalog.db"), range(32)
            ))
        assert len({id(c) for c in catalogs}) == 1
        catalogs[0].create_namespace_if_not_exists("gold")
        assert ("gold",) in catalogs[0].list_namespaces()
    finally:
        iceberg_setup.reset_catalog_cache()
