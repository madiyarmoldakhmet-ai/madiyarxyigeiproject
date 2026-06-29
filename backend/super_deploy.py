from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from solcx import compile_standard, get_installed_solc_versions, install_solc
from solcx.exceptions import SolcError
from web3 import Web3
from web3.exceptions import TimeExhausted

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
ENV_PATH = SCRIPT_DIR / ".env"
CONTRACT_PATH = PROJECT_ROOT / "contracts" / "IdeaNotary.sol"
CONTRACT_NAME = "IdeaNotary"
GAS_BUFFER_MULTIPLIER = Decimal("1.20")
DEFAULT_TIMEOUT_SECONDS = 180


class DeploymentError(Exception):
    """Raised when the deployment flow cannot complete safely."""


@dataclass
class DeployConfig:
    env_path: Path
    contract_path: Path
    rpc_url: str
    private_key: str
    chain_id: int | None
    timeout_seconds: int
    rpc_key_used: str
    private_key_used: str


def status(message: str) -> None:
    print(f"[+] {message}", flush=True)


def warn(message: str) -> None:
    print(f"[!] {message}", flush=True)


def fail(message: str) -> None:
    print(f"[x] {message}", file=sys.stderr, flush=True)


def short_address(address: str) -> str:
    return f"{address[:6]}...{address[-4:]}"


def format_eth(amount_wei: int) -> str:
    amount_eth = Decimal(amount_wei) / Decimal(10**18)
    return f"{amount_eth:.6f} ETH"


def rpc_error_message(exc: Exception) -> str:
    if not exc.args:
        return str(exc)

    payload = exc.args[0]
    if isinstance(payload, dict):
        message = payload.get("message") or str(payload)
        code = payload.get("code")
        return f"{message} (code {code})" if code is not None else message
    return str(payload)


def load_config(env_path: Path, contract_path: Path) -> DeployConfig:
    if not env_path.exists():
        raise DeploymentError(
            f"Missing .env file at {env_path}. Copy backend/.env.example to backend/.env first."
        )
    if not contract_path.exists():
        raise DeploymentError(f"Contract not found at {contract_path}.")

    env_values = {key: value for key, value in dotenv_values(env_path).items() if value is not None}

    rpc_key_used = "RPC_URL" if env_values.get("RPC_URL") else "WEB3_PROVIDER_URL"
    rpc_url = env_values.get("RPC_URL") or env_values.get("WEB3_PROVIDER_URL")
    if not rpc_url:
        raise DeploymentError("Missing RPC_URL in .env.")

    private_key_key = "PRIVATE_KEY" if env_values.get("PRIVATE_KEY") else "RELAYER_PRIVATE_KEY"
    private_key = env_values.get("PRIVATE_KEY") or env_values.get("RELAYER_PRIVATE_KEY")
    if not private_key:
        raise DeploymentError("Missing PRIVATE_KEY in .env.")
    if not private_key.startswith("0x"):
        private_key = f"0x{private_key}"

    try:
        Web3().eth.account.from_key(private_key)
    except ValueError as exc:
        raise DeploymentError("PRIVATE_KEY is not a valid EVM private key.") from exc

    chain_id: int | None = None
    raw_chain_id = env_values.get("CHAIN_ID")
    if raw_chain_id:
        try:
            chain_id = int(raw_chain_id)
        except ValueError as exc:
            raise DeploymentError("CHAIN_ID must be an integer.") from exc

    timeout_seconds = DEFAULT_TIMEOUT_SECONDS
    raw_timeout = env_values.get("TX_TIMEOUT_SECONDS")
    if raw_timeout:
        try:
            timeout_seconds = int(raw_timeout)
        except ValueError as exc:
            raise DeploymentError("TX_TIMEOUT_SECONDS must be an integer.") from exc

    return DeployConfig(
        env_path=env_path,
        contract_path=contract_path,
        rpc_url=rpc_url,
        private_key=private_key,
        chain_id=chain_id,
        timeout_seconds=timeout_seconds,
        rpc_key_used=rpc_key_used,
        private_key_used=private_key_key,
    )


def extract_solidity_version(source_code: str) -> str:
    pragma_match = re.search(r"pragma\s+solidity\s+([^;]+);", source_code)
    if not pragma_match:
        raise DeploymentError("Unable to find a Solidity pragma in IdeaNotary.sol.")

    version_match = re.search(r"(\d+\.\d+\.\d+)", pragma_match.group(1))
    if not version_match:
        raise DeploymentError("Unable to parse a concrete Solidity version from the pragma.")
    return version_match.group(1)


def ensure_solc(version: str) -> None:
    installed_versions = {str(item) for item in get_installed_solc_versions()}
    if version not in installed_versions:
        status(f"Installing solc {version} via py-solc-x...")
        install_solc(version, show_progress=False)


def compile_contract(contract_path: Path) -> tuple[list[dict[str, Any]], str, str]:
    source_code = contract_path.read_text(encoding="utf-8")
    solc_version = extract_solidity_version(source_code)

    status(f"Preparing Solidity compiler {solc_version}")
    ensure_solc(solc_version)

    status(f"Compiling {contract_path.name}")
    try:
        compiled = compile_standard(
            {
                "language": "Solidity",
                "sources": {
                    contract_path.name: {
                        "content": source_code,
                    }
                },
                "settings": {
                    "optimizer": {"enabled": True, "runs": 200},
                    "outputSelection": {
                        "*": {
                            "*": ["abi", "evm.bytecode.object"],
                        }
                    },
                },
            },
            solc_version=solc_version,
        )
    except SolcError as exc:
        raise DeploymentError(f"Solidity compilation failed:\n{exc}") from exc

    try:
        contract_data = compiled["contracts"][contract_path.name][CONTRACT_NAME]
        abi = contract_data["abi"]
        bytecode = contract_data["evm"]["bytecode"]["object"]
    except KeyError as exc:
        raise DeploymentError(f"Compiled output is missing the {CONTRACT_NAME} artifact.") from exc

    if not bytecode:
        raise DeploymentError("Compilation succeeded but the contract bytecode is empty.")

    return abi, bytecode, solc_version


def build_fee_params(web3: Web3) -> dict[str, int]:
    latest_block = web3.eth.get_block("latest")
    base_fee = latest_block.get("baseFeePerGas")
    if base_fee is not None:
        try:
            priority_fee = int(web3.eth.max_priority_fee)
        except Exception:
            priority_fee = web3.to_wei(0.05, "gwei")
        priority_fee = max(priority_fee, web3.to_wei(0.05, "gwei"))
        max_fee = int(base_fee * 2 + priority_fee)
        return {
            "maxPriorityFeePerGas": priority_fee,
            "maxFeePerGas": max_fee,
        }

    return {"gasPrice": int(web3.eth.gas_price)}


def connect_web3(rpc_url: str) -> Web3:
    provider = Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 60})
    web3 = Web3(provider)
    if not web3.is_connected():
        raise DeploymentError(f"Could not connect to RPC endpoint: {rpc_url}")
    return web3


def deploy_contract(
    web3: Web3,
    abi: list[dict[str, Any]],
    bytecode: str,
    private_key: str,
    configured_chain_id: int | None,
    timeout_seconds: int,
) -> tuple[str, str, int, int, int]:
    account = web3.eth.account.from_key(private_key)
    wallet_address = account.address
    live_chain_id = int(web3.eth.chain_id)

    if configured_chain_id is not None and configured_chain_id != live_chain_id:
        raise DeploymentError(
            f"CHAIN_ID={configured_chain_id} does not match the RPC network chain id {live_chain_id}."
        )

    status(f"Connected to chain id {live_chain_id} as {short_address(wallet_address)}")
    contract = web3.eth.contract(abi=abi, bytecode=bytecode)
    constructor = contract.constructor(wallet_address)
    fee_params = build_fee_params(web3)
    nonce = web3.eth.get_transaction_count(wallet_address, "pending")

    try:
        estimated_gas = constructor.estimate_gas({"from": wallet_address})
    except ValueError as exc:
        raise DeploymentError(f"Gas estimation failed: {rpc_error_message(exc)}") from exc

    gas_limit = int(Decimal(estimated_gas) * GAS_BUFFER_MULTIPLIER)
    fee_per_gas = fee_params.get("maxFeePerGas", fee_params.get("gasPrice"))
    assert fee_per_gas is not None

    wallet_balance = int(web3.eth.get_balance(wallet_address))
    required_balance = gas_limit * fee_per_gas

    status(
        f"Estimated deploy cost: {format_eth(required_balance)} "
        f"(wallet balance: {format_eth(wallet_balance)})"
    )
    if wallet_balance < required_balance:
        raise DeploymentError(
            "Insufficient balance for deployment. "
            f"Need at least {format_eth(required_balance)}, found {format_eth(wallet_balance)}."
        )

    transaction = constructor.build_transaction(
        {
            "from": wallet_address,
            "chainId": live_chain_id,
            "nonce": nonce,
            "gas": gas_limit,
            **fee_params,
        }
    )

    status("Signing deployment transaction")
    signed_tx = account.sign_transaction(transaction)

    try:
        tx_hash_bytes = web3.eth.send_raw_transaction(signed_tx.raw_transaction)
    except ValueError as exc:
        message = rpc_error_message(exc)
        if "insufficient funds" in message.lower():
            raise DeploymentError(
                "RPC rejected the transaction because the deployer wallet is underfunded."
            ) from exc
        raise DeploymentError(f"RPC rejected the deployment transaction: {message}") from exc

    tx_hash = tx_hash_bytes.hex()
    status(f"Deployment transaction broadcast: {tx_hash}")

    try:
        receipt = web3.eth.wait_for_transaction_receipt(tx_hash_bytes, timeout=timeout_seconds)
    except TimeExhausted as exc:
        raise DeploymentError(
            f"Timed out waiting {timeout_seconds}s for deployment confirmation."
        ) from exc

    if receipt.status != 1:
        raise DeploymentError("Deployment transaction was mined but reverted.")
    if not receipt.contractAddress:
        raise DeploymentError("Deployment receipt did not include a contract address.")

    return receipt.contractAddress, tx_hash, int(receipt.gasUsed), wallet_balance, required_balance


def replace_or_append(lines: list[str], key: str, value: str) -> bool:
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    replacement = f"{key}={value}"
    for index, line in enumerate(lines):
        if pattern.match(line):
            lines[index] = replacement
            return True
    lines.append(replacement)
    return False


def replace_if_present(lines: list[str], key: str, value: str) -> bool:
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    replacement = f"{key}={value}"
    for index, line in enumerate(lines):
        if pattern.match(line):
            lines[index] = replacement
            return True
    return False


def update_env_file(env_path: Path, contract_address: str) -> None:
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    replace_or_append(lines, "CONTRACT_ADDRESS", contract_address)
    replace_or_append(lines, "MOCK_CHAIN", "false")

    # Keep older env files in sync when those legacy keys already exist.
    replace_if_present(lines, "IDEA_NOTARY_CONTRACT_ADDRESS", contract_address)

    env_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def main() -> int:
    try:
        status(f"Loading deployment config from {ENV_PATH}")
        config = load_config(ENV_PATH, CONTRACT_PATH)

        if config.rpc_key_used != "RPC_URL":
            warn(f"RPC_URL not found, falling back to {config.rpc_key_used}.")
        if config.private_key_used != "PRIVATE_KEY":
            warn(f"PRIVATE_KEY not found, falling back to {config.private_key_used}.")

        abi, bytecode, solc_version = compile_contract(config.contract_path)
        status(f"Compilation complete using solc {solc_version}")

        status("Connecting to RPC endpoint")
        web3 = connect_web3(config.rpc_url)

        contract_address, tx_hash, gas_used, wallet_balance, required_balance = deploy_contract(
            web3=web3,
            abi=abi,
            bytecode=bytecode,
            private_key=config.private_key,
            configured_chain_id=config.chain_id,
            timeout_seconds=config.timeout_seconds,
        )

        status(f"Contract deployed at {contract_address}")
        status(f"Gas used: {gas_used}")
        status(
            "Updating backend/.env with CONTRACT_ADDRESS and MOCK_CHAIN=false"
        )
        update_env_file(config.env_path, contract_address)

        print()
        print("Deployment complete")
        print(f"  Contract: {contract_address}")
        print(f"  Tx hash:  {tx_hash}")
        print(f"  Balance:  {format_eth(wallet_balance)}")
        print(f"  Budget:   {format_eth(required_balance)} estimated")
        return 0
    except DeploymentError as exc:
        fail(str(exc))
        return 1
    except KeyboardInterrupt:
        fail("Deployment cancelled.")
        return 130
    except Exception as exc:
        fail(f"Unexpected error: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
