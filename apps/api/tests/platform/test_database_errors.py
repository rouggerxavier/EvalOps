"""What the database refuses: the person's text or a repeated name gets an answer, and everything else is still a failure."""
import pytest
from fastapi.testclient import TestClient
from psycopg import errors
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import Session

from app.main import app

client = TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("error, status, detail", [
    (DataError("", {}, errors.DataError("PostgreSQL text fields cannot contain NUL (0x00) bytes")), 422, "invalid_text"),
    (DataError("", {}, errors.StringDataRightTruncation("value too long for type character varying(255)")), 422, "text_too_long"),
    (DataError("", {}, errors.NumericValueOutOfRange("integer out of range")), 500, None),
    (IntegrityError("", {}, errors.UniqueViolation("duplicate key value")), 409, "resource_conflict"),
    (IntegrityError("", {}, errors.ForeignKeyViolation("violates foreign key constraint")), 500, None),
])
def test_only_the_request_text_and_names_are_the_clients_fault(monkeypatch, error, status, detail):
    def refuse(*_, **__):
        raise error

    monkeypatch.setattr(Session, "query", refuse)
    response = client.post("/v1/auth/login", json={"email": "a@example.com", "password": "x"})
    assert response.status_code == status
    assert detail is None or response.json() == {"detail": detail}
