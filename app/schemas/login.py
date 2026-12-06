from pydantic import BaseModel, EmailStr, Field, field_validator


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    refresh_token: str | None = None
    expires_in: int | None = None
    csrf_token: str | None = None


class RefreshTokenRequest(BaseModel):
    refresh_token: str | None = Field(default=None, min_length=20, max_length=256)


class LoginPinRequest(BaseModel):
    identifier: str = Field(min_length=3, max_length=255)
    pin: str = Field(min_length=6, max_length=6)

    @field_validator("pin")
    @classmethod
    def validate_pin(cls, value: str) -> str:
        if not value.isdigit():
            raise ValueError("Login PIN must contain six digits.")
        return value


class SetLoginPinRequest(BaseModel):
    reset_token: str = Field(min_length=20, max_length=200)
    pin: str = Field(min_length=6, max_length=6)

    @field_validator("pin")
    @classmethod
    def validate_pin(cls, value: str) -> str:
        if not value.isdigit():
            raise ValueError("Login PIN must contain six digits.")
        return value
