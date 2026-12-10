from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class TuyaRegion(StrEnum):
    US = "us"
    EU = "eu"
    CN = "cn"
    IN = "in"


class TuyaApiResponse[T](BaseModel):
    model_config = ConfigDict(extra="ignore")

    success: bool = True
    t: int = Field(default=0, description="Server timestamp in milliseconds")
    tid: str | None = Field(default=None, description="Transaction ID")
    result: T | None = Field(default=None, description="Data payload")
    code: int | None = Field(default=None, description="Tuya Error Code if success is False")
    msg: str | None = Field(default=None, description="Tuya Error Message")


class TuyaErrorResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    success: bool = False
    code: int
    msg: str
    t: int
    tid: str | None = None
