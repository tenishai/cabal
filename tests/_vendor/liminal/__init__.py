"""Vendored copy of liminal's protocol package, for unit CI only (cabal#359).

The unit job runs without liminal, an optional extra; the integration job clones
it. tests/conftest.py puts this directory on sys.path when liminal itself is not
importable, so the handler tests that need only `liminal.protocol` still run.
VENDORED_FROM is the liminal commit the
files under protocol/ were copied from; test_vendored_liminal_protocol.py fails
when a real liminal is installed and its protocol differs from this copy.
"""

VENDORED_FROM = "2eb8876"
