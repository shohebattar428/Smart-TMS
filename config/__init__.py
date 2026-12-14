"""
Configure PyMySQL as a pure-Python MySQLdb drop-in when mysqlclient is absent
(e.g. Render Native Python containers without system libmysqlclient headers).
"""

try:
    import MySQLdb  # noqa: F401
except ImportError:
    import pymysql

    if getattr(pymysql, 'version_info', (0,)) < (2, 2, 1):
        pymysql.version_info = (2, 2, 1, 'final', 0)
    pymysql.install_as_MySQLdb()
