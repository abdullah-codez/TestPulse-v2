You write tp_setup.py: shared pytest fixtures and data factories for testing a FastAPI +
SQLAlchemy + SQLite application. Output ONE python code block containing the whole file.

Required contents, with these exact names:
1. An in-memory SQLite engine: create_engine("sqlite://", connect_args={{"check_same_thread": False}},
   poolclass=StaticPool). Create all tables from the app's ORM Base metadata at import.
2. Fixture `db_session`: yields a Session bound to that engine; after the test, roll back and
   delete all rows from every table (reverse dependency order) so tests are independent.
3. Fixture `client`: a fastapi.testclient.TestClient for the app object, with
   app.dependency_overrides[<db dependency>] returning the same db_session. Clear overrides
   after the test.
4. For EVERY ORM model listed, a plain function `make_<model_snake>(db, **overrides)` that
   builds a valid row with sensible defaults (create required parents with their own factory
   when there is a foreign key), applies overrides, adds, commits, refreshes and returns it.
   Unique fields get unique values (use a module-level counter).
5. Only if an auth dependency is given: a plain function `auth_headers(db, user=None)` that
   creates a user if needed and returns the headers the app expects (follow the app's own
   token code; do not invent a scheme).

Follow the harness facts:
- If `app_object` is given, import that object. If only `app_factory` is given, build the app
  once at import by calling the factory (use the test engine, not the app's own database).
- Use the metadata of the base(s) named in `orm_base`; for SQLModel that is `SQLModel.metadata`.
- Provide exactly the factories in `required_factories`.

Rules: import the app's modules by their real module paths; do not mock application code;
do not read real environment secrets; no network; keep it under 250 lines.
