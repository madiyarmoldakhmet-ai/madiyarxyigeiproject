// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// @title IdeaNotary
/// @notice Minimal registry for timestamping idea hashes on-chain.
/// @dev `registerIdeaFor` is included so a backend relayer can preserve the real user wallet.
contract IdeaNotary {
    event IdeaRegistered(
        address indexed owner,
        bytes32 indexed ideaHash,
        uint256 timestamp,
        bool relayed
    );

    mapping(address => mapping(bytes32 => uint256)) private _ideaTimestamps;

    address public immutable relayer;

    constructor(address _relayer) {
        require(_relayer != address(0), "relayer=0");
        relayer = _relayer;
    }

    modifier onlyRelayer() {
        require(msg.sender == relayer, "only relayer");
        _;
    }

    /// @notice Direct self-registration for wallets interacting with the contract themselves.
    function registerIdea(bytes32 _hash) external {
        _register(msg.sender, _hash, false);
    }

    /// @notice Relayer entrypoint so the backend can register on behalf of the user wallet.
    function registerIdeaFor(address _owner, bytes32 _hash) external onlyRelayer {
        _register(_owner, _hash, true);
    }

    /// @notice Verifies whether the caller has already registered a given hash.
    function verifyIdea(bytes32 _hash) external view returns (bool registered, uint256 timestamp) {
        timestamp = _ideaTimestamps[msg.sender][_hash];
        registered = timestamp != 0;
    }

    /// @notice Helper getter for backend/admin verification flows.
    function ideaTimestamps(address _owner, bytes32 _hash) external view returns (uint256 timestamp) {
        return _ideaTimestamps[_owner][_hash];
    }

    function _register(address _owner, bytes32 _hash, bool relayed) internal {
        require(_owner != address(0), "owner=0");
        require(_hash != bytes32(0), "hash=0");
        require(_ideaTimestamps[_owner][_hash] == 0, "idea exists");

        uint256 registeredAt = block.timestamp;
        _ideaTimestamps[_owner][_hash] = registeredAt;

        emit IdeaRegistered(_owner, _hash, registeredAt, relayed);
    }
}
