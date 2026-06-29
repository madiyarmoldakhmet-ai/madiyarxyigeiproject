from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Generator

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from hexbytes import HexBytes
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import Boolean, DateTime, Integer, String, Text, UniqueConstraint, create_engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from web3 import Web3
from web3.contract import Contract
from web3.exceptions import ContractLogicError, TimeExhausted

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("idea-notary-api")
BASE_DIR = Path(__file__).resolve().parent


def normalize_idea_hash(value: str) -> str:
    normalized = value.lower()
    if not normalized.startswith("0x"):
        normalized = f"0x{normalized}"

    try:
        hash_bytes = HexBytes(normalized)
    except ValueError as exc:
        raise ValueError("idea_hash must be a valid 32-byte hex string") from exc

    if len(hash_bytes) != 32:
        raise ValueError("idea_hash must be a valid 32-byte hex string")
    return normalized


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "Idea Fraud Prevention API"
    environment: str = "development"
    database_url: str = Field(
        default="sqlite:///./idea_notary.db",
        validation_alias=AliasChoices("DATABASE_URL"),
    )
    web3_provider_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("RPC_URL", "WEB3_PROVIDER_URL"),
    )
    contract_address: str | None = Field(
        default=None,
        validation_alias=AliasChoices("CONTRACT_ADDRESS", "IDEA_NOTARY_CONTRACT_ADDRESS"),
    )
    relayer_private_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices("PRIVATE_KEY", "RELAYER_PRIVATE_KEY"),
    )
    chain_id: int = Field(default=84532, validation_alias=AliasChoices("CHAIN_ID"))
    chain_name: str = Field(default="base-sepolia", validation_alias=AliasChoices("CHAIN_NAME"))
    mock_chain: bool = Field(default=True, validation_alias=AliasChoices("MOCK_CHAIN"))
    tx_timeout_seconds: int = Field(
        default=120,
        validation_alias=AliasChoices("TX_TIMEOUT_SECONDS"),
    )
    allowed_origins: str = Field(default="*", validation_alias=AliasChoices("ALLOWED_ORIGINS"))

    @property
    def cors_origins(self) -> list[str]:
        if self.allowed_origins.strip() == "*":
            return ["*"]
        return [origin.strip() for origin in self.allowed_origins.split(",") if origin.strip()]


settings = Settings()


class Base(DeclarativeBase):
    pass


class IdeaRecord(Base):
    __tablename__ = "idea_records"
    __table_args__ = (
        UniqueConstraint("wallet_address", "idea_hash", name="uq_wallet_address_idea_hash"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    wallet_address: Mapped[str] = mapped_column(String(42), index=True, nullable=False)
    idea_hash: Mapped[str] = mapped_column(String(66), index=True, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    tx_hash: Mapped[str] = mapped_column(String(66), nullable=False)
    chain_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    network: Mapped[str] = mapped_column(String(64), nullable=False)
    contract_address: Mapped[str | None] = mapped_column(String(42), nullable=True)
    is_mock: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )


engine_kwargs = {
    "pool_pre_ping": True,
    "future": True,
}
if settings.database_url.startswith("sqlite"):
    engine_kwargs["connect_args"] = {"check_same_thread": False}

engine = create_engine(settings.database_url, **engine_kwargs)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


IDEA_NOTARY_ABI = [
    {
        "inputs": [{"internalType": "address", "name": "_relayer", "type": "address"}],
        "stateMutability": "nonpayable",
        "type": "constructor",
    },
    {
        "anonymous": False,
        "inputs": [
            {"indexed": True, "internalType": "address", "name": "owner", "type": "address"},
            {"indexed": True, "internalType": "bytes32", "name": "ideaHash", "type": "bytes32"},
            {"indexed": False, "internalType": "uint256", "name": "timestamp", "type": "uint256"},
            {"indexed": False, "internalType": "bool", "name": "relayed", "type": "bool"},
        ],
        "name": "IdeaRegistered",
        "type": "event",
    },
    {
        "inputs": [],
        "name": "relayer",
        "outputs": [{"internalType": "address", "name": "", "type": "address"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [
            {"internalType": "address", "name": "_owner", "type": "address"},
            {"internalType": "bytes32", "name": "_hash", "type": "bytes32"},
        ],
        "name": "ideaTimestamps",
        "outputs": [{"internalType": "uint256", "name": "timestamp", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [{"internalType": "bytes32", "name": "_hash", "type": "bytes32"}],
        "name": "registerIdea",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [
            {"internalType": "address", "name": "_owner", "type": "address"},
            {"internalType": "bytes32", "name": "_hash", "type": "bytes32"},
        ],
        "name": "registerIdeaFor",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [{"internalType": "bytes32", "name": "_hash", "type": "bytes32"}],
        "name": "verifyIdea",
        "outputs": [
            {"internalType": "bool", "name": "registered", "type": "bool"},
            {"internalType": "uint256", "name": "timestamp", "type": "uint256"},
        ],
        "stateMutability": "view",
        "type": "function",
    },
]


class BlockchainRegistration(BaseModel):
    tx_hash: str
    registered_at: datetime
    network: str
    contract_address: str | None
    is_mock: bool


class BlockchainVerification(BaseModel):
    registered: bool
    registered_at: datetime | None
    network: str
    is_mock: bool


class IdeaRegistrationRequest(BaseModel):
    wallet_address: str = Field(..., description="EVM wallet address that owns the idea")
    idea_hash: str = Field(..., description="0x-prefixed SHA-256 digest of the PDF")
    description: str = Field(..., min_length=10, max_length=10000)

    @field_validator("wallet_address")
    @classmethod
    def validate_wallet_address(cls, value: str) -> str:
        if not Web3.is_address(value):
            raise ValueError("Invalid wallet address")
        return Web3.to_checksum_address(value)

    @field_validator("idea_hash")
    @classmethod
    def validate_idea_hash(cls, value: str) -> str:
        return normalize_idea_hash(value)


class IdeaVerificationRequest(BaseModel):
    wallet_address: str
    idea_hash: str

    @field_validator("wallet_address")
    @classmethod
    def validate_wallet_address(cls, value: str) -> str:
        if not Web3.is_address(value):
            raise ValueError("Invalid wallet address")
        return Web3.to_checksum_address(value)

    @field_validator("idea_hash")
    @classmethod
    def validate_idea_hash(cls, value: str) -> str:
        return normalize_idea_hash(value)


class IdeaRecordResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    wallet_address: str
    idea_hash: str
    description: str
    tx_hash: str
    chain_timestamp: datetime
    network: str
    contract_address: str | None
    is_mock: bool
    created_at: datetime


class RegistrationResponse(BaseModel):
    status: str
    record: IdeaRecordResponse


class VerificationResponse(BaseModel):
    wallet_address: str
    idea_hash: str
    registered_on_chain: bool
    chain_timestamp: datetime | None
    network: str
    is_mock: bool
    database_record: IdeaRecordResponse | None = None


class BlockchainService:
    def __init__(self, app_settings: Settings):
        self.settings = app_settings
        self.web3: Web3 | None = None
        self.contract: Contract | None = None
        self.relayer_address: str | None = None

        if self.settings.mock_chain:
            logger.info("MOCK_CHAIN is enabled. Contract writes will be simulated.")
            return

        if not all(
            [
                self.settings.web3_provider_url,
                self.settings.contract_address,
                self.settings.relayer_private_key,
            ]
        ):
            raise RuntimeError(
                "Real chain mode requires RPC_URL, CONTRACT_ADDRESS, and PRIVATE_KEY "
                "(legacy WEB3_PROVIDER_URL / IDEA_NOTARY_CONTRACT_ADDRESS / RELAYER_PRIVATE_KEY "
                "are also accepted)."
            )

        self.web3 = Web3(Web3.HTTPProvider(self.settings.web3_provider_url))
        if not self.web3.is_connected():
            raise RuntimeError("Unable to connect to the configured Web3 provider.")

        self.relayer_address = self.web3.eth.account.from_key(
            self.settings.relayer_private_key
        ).address
        self.contract = self.web3.eth.contract(
            address=Web3.to_checksum_address(self.settings.contract_address),
            abi=IDEA_NOTARY_ABI,
        )
        logger.info(
            "Connected to %s with relayer %s",
            self.settings.chain_name,
            self.relayer_address,
        )

    def register_idea(self, wallet_address: str, idea_hash: str) -> BlockchainRegistration:
        if self.settings.mock_chain:
            now = datetime.now(timezone.utc)
            tx_hash = Web3.keccak(text=f"{wallet_address}:{idea_hash}:{now.isoformat()}").hex()
            return BlockchainRegistration(
                tx_hash=tx_hash,
                registered_at=now,
                network=f"{self.settings.chain_name}-mock",
                contract_address=self.settings.contract_address,
                is_mock=True,
            )

        assert self.web3 is not None
        assert self.contract is not None
        assert self.relayer_address is not None

        hash_bytes = HexBytes(idea_hash)
        transaction = self.contract.functions.registerIdeaFor(
            Web3.to_checksum_address(wallet_address),
            hash_bytes,
        ).build_transaction(
            {
                "from": self.relayer_address,
                "chainId": self.settings.chain_id,
                "nonce": self.web3.eth.get_transaction_count(self.relayer_address),
            }
        )
        transaction["gas"] = int(self.web3.eth.estimate_gas(transaction) * 1.15)
        transaction.update(self._fee_fields())

        signed_tx = self.web3.eth.account.sign_transaction(
            transaction,
            private_key=self.settings.relayer_private_key,
        )

        try:
            tx_hash = self.web3.eth.send_raw_transaction(signed_tx.raw_transaction)
            receipt = self.web3.eth.wait_for_transaction_receipt(
                tx_hash,
                timeout=self.settings.tx_timeout_seconds,
            )
        except TimeExhausted as exc:
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="Timed out waiting for transaction confirmation.",
            ) from exc

        if receipt.status != 1:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Transaction reverted on-chain.",
            )

        timestamp = self.contract.functions.ideaTimestamps(
            Web3.to_checksum_address(wallet_address),
            hash_bytes,
        ).call()

        return BlockchainRegistration(
            tx_hash=tx_hash.hex(),
            registered_at=datetime.fromtimestamp(timestamp, tz=timezone.utc),
            network=self.settings.chain_name,
            contract_address=self.contract.address,
            is_mock=False,
        )

    def verify_idea(self, wallet_address: str, idea_hash: str) -> BlockchainVerification:
        if self.settings.mock_chain:
            return BlockchainVerification(
                registered=False,
                registered_at=None,
                network=f"{self.settings.chain_name}-mock",
                is_mock=True,
            )

        assert self.contract is not None
        timestamp = self.contract.functions.ideaTimestamps(
            Web3.to_checksum_address(wallet_address),
            HexBytes(idea_hash),
        ).call()

        return BlockchainVerification(
            registered=timestamp != 0,
            registered_at=datetime.fromtimestamp(timestamp, tz=timezone.utc) if timestamp else None,
            network=self.settings.chain_name,
            is_mock=False,
        )

    def _fee_fields(self) -> dict[str, int]:
        assert self.web3 is not None

        latest_block = self.web3.eth.get_block("latest")
        base_fee = latest_block.get("baseFeePerGas")
        if base_fee:
            priority_fee = self.web3.to_wei(0.05, "gwei")
            return {
                "maxPriorityFeePerGas": priority_fee,
                "maxFeePerGas": int(base_fee * 2 + priority_fee),
            }
        return {"gasPrice": self.web3.eth.gas_price}


blockchain_service = BlockchainService(settings)


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(bind=engine)
    logger.info("Database initialized.")
    yield


app = FastAPI(
    title=settings.app_name,
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
def healthcheck() -> dict[str, str | bool]:
    return {
        "status": "ok",
        "environment": settings.environment,
        "chain": settings.chain_name,
        "mock_chain": settings.mock_chain,
    }


@app.post(
    "/api/ideas/register",
    response_model=RegistrationResponse,
    status_code=status.HTTP_201_CREATED,
)
def register_idea(payload: IdeaRegistrationRequest, db: Session = Depends(get_db)) -> RegistrationResponse:
    existing = db.scalar(
        select(IdeaRecord).where(
            IdeaRecord.wallet_address == payload.wallet_address,
            IdeaRecord.idea_hash == payload.idea_hash,
        )
    )
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This wallet already registered the same idea hash.",
        )

    try:
        chain_result = blockchain_service.register_idea(payload.wallet_address, payload.idea_hash)
    except ContractLogicError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Contract rejected registration: {exc}",
        ) from exc

    record = IdeaRecord(
        wallet_address=payload.wallet_address,
        idea_hash=payload.idea_hash,
        description=payload.description,
        tx_hash=chain_result.tx_hash,
        chain_timestamp=chain_result.registered_at,
        network=chain_result.network,
        contract_address=chain_result.contract_address,
        is_mock=chain_result.is_mock,
    )
    db.add(record)

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A duplicate idea hash registration already exists for this wallet.",
        ) from exc

    db.refresh(record)
    return RegistrationResponse(status="registered", record=IdeaRecordResponse.model_validate(record))


@app.post("/api/ideas/verify", response_model=VerificationResponse)
def verify_idea(payload: IdeaVerificationRequest, db: Session = Depends(get_db)) -> VerificationResponse:
    db_record = db.scalar(
        select(IdeaRecord).where(
            IdeaRecord.wallet_address == payload.wallet_address,
            IdeaRecord.idea_hash == payload.idea_hash,
        )
    )

    chain_result = blockchain_service.verify_idea(payload.wallet_address, payload.idea_hash)
    if settings.mock_chain and db_record:
        chain_result = BlockchainVerification(
            registered=True,
            registered_at=db_record.chain_timestamp,
            network=db_record.network,
            is_mock=True,
        )

    return VerificationResponse(
        wallet_address=payload.wallet_address,
        idea_hash=payload.idea_hash,
        registered_on_chain=chain_result.registered,
        chain_timestamp=chain_result.registered_at,
        network=chain_result.network,
        is_mock=chain_result.is_mock,
        database_record=IdeaRecordResponse.model_validate(db_record) if db_record else None,
    )
