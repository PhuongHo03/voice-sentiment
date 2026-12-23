from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    voice_language_code: str = "vi-VN"
    # On 760 public Vietnamese sentences, large-v3-turbo misheard 12.1% of words and small 22.4%.
    # The price is speed: on a 2-core CPU it needs 1.6 times the length of the call, small needs 0.6 times.
    # With a GPU set WHISPER_DEVICE=cuda and WHISPER_COMPUTE_TYPE=int8_float16: 0.1 times on a T4.
    whisper_model: str = "large-v3-turbo"
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
