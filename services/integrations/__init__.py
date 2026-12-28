"""External services other than brokers, one package per service.

Each package exports a ``build_<name>_integration()`` function that returns a
``relay_core.integration.Integration``: what the service adds to the relay
process. ``relay_core.main`` is the only core module that imports from here.
"""
