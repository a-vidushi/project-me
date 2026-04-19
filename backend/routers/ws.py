"""
ws.py — Real-Time WebSocket Arena (Phase 3)
=============================================
WHY THIS FILE EXISTS:
  Phase 3 of iss-project.md requires:
    1. Live Lobby: show all online users, update via WebSocket (no page refresh)
    2. Challenge Protocol: User A challenges User B with real-time alerts
    3. Room Isolation: dedicated WebSocket room per match
    4. Tic-Tac-Toe: authoritative server-side game state (anti-cheat)

WHY NATIVE WEBSOCKETS (not socket.io):
  iss-project.md says "WebSocket communication (e.g. using FastAPI)".
  FastAPI has built-in WebSocket support, so we use that directly.
  The frontend (lobby.html, game.html) has been updated to use the
  browser's native WebSocket API (no socket.io library needed).

MESSAGE FORMAT:
  All messages are JSON with this structure:
    { "type": "<event_name>", "payload": { ... } }

  This replaces socket.io's event-based system (socket.emit / socket.on)
  with a simple type-based dispatch pattern.

ARCHITECTURE:
  - LobbyManager: tracks who's online and their WebSocket connections
  - rooms dict: in-memory game state for active Tic-Tac-Toe matches
  - /ws/lobby: one persistent connection per logged-in user
  - /ws/game/{room_id}: one connection per player per game room
"""

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
import json
import uuid
import logging
from typing import Dict

from backend.routers.auth import get_current_user_from_cookie
from backend.db import get_mysql_connection

router = APIRouter()
logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════════════════════
#  LOBBY MANAGER
#  Keeps track of all connected users and broadcasts lobby updates.
# ═══════════════════════════════════════════════════════════════════════════════

class LobbyManager:
    """
    Manages WebSocket connections for the lobby page.

    WHY a class instead of global dicts?
      - Encapsulates all lobby-related state and logic.
      - Makes it easy to broadcast to all connected users.
      - active_connections maps uid → WebSocket
      - user_data maps uid → {uid, name, elo_rating}
    """

    def __init__(self):
        self.active_connections: Dict[str, WebSocket] = {}
        self.game_connections: Dict[str, WebSocket] = {}
        self.user_data: Dict[str, dict] = {}

    async def connect(self, websocket: WebSocket, uid: str, user_info: dict):
        """Accept the WebSocket, register the user, then tell everyone."""
        await websocket.accept()
        self.active_connections[uid] = websocket
        user_info["status"] = "lobby"
        self.user_data[uid] = user_info
        # Sync MySQL: user is now online
        self._set_online(uid, True)
        # Broadcast updated player list to ALL connected lobby clients
        await self.broadcast_lobby()

    async def disconnect(self, uid: str):
        """Remove the user and notify everyone they left."""
        if uid in self.active_connections:
            del self.active_connections[uid]
        if uid in self.user_data:
            # If they just transitioned to game, don't delete them from user_data
            if self.user_data[uid].get("status") != "in_game":
                del self.user_data[uid]
                # Sync MySQL: user is now offline
                self._set_online(uid, False)
        await self.broadcast_lobby()
        
    async def join_game(self, uid: str, user_info: dict, game_ws: WebSocket):
        user_info["status"] = "in_game"
        self.user_data[uid] = user_info
        self.game_connections[uid] = game_ws
        await self.broadcast_lobby()
        
    async def leave_game(self, uid: str):
        if uid in self.game_connections:
            del self.game_connections[uid]
        if uid in self.user_data:
            # If they have already reconnected to the lobby, don't delete them!
            if uid in self.active_connections:
                self.user_data[uid]["status"] = "lobby"
            else:
                del self.user_data[uid]
                # Sync MySQL: user is now offline (not in lobby or game)
                self._set_online(uid, False)
        await self.broadcast_lobby()

    def _set_online(self, uid: str, online: bool):
        """Update is_online in MySQL to mirror lobby presence."""
        try:
            conn = get_mysql_connection()
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE users SET is_online = %s WHERE uid = %s",
                (online, uid)
            )
            conn.commit()
            conn.close()
        except Exception as e:
            logger.error(f"Failed to set is_online={online} for {uid}: {e}")

    async def broadcast_lobby(self):
        """
        Send the full list of online players to every connected lobby client.

        WHY send the full list instead of diffs?
          - Simpler and more reliable. If a client misses one message,
            the next broadcast corrects it automatically.
          - With ~200 students, the payload is tiny (a few KB).
        """
        players_list = [
            {"uid": uid, "name": data["name"], "elo_rating": data["elo_rating"], "status": data.get("status", "lobby")}
            for uid, data in self.user_data.items()
        ]
        message = {"type": "lobby_update", "payload": players_list}

        # Send to each connected client; ignore any that have already disconnected
        for ws in list(self.active_connections.values()):
            try:
                await ws.send_json(message)
            except Exception:
                pass  # Will be cleaned up when their read loop raises WebSocketDisconnect

    async def send_to_user(self, uid: str, message: dict):
        """Send a message to a specific user in the lobby."""
        ws = self.active_connections.get(uid)
        if ws:
            try:
                await ws.send_json(message)
            except Exception:
                pass

    async def send_to_user_anywhere(self, uid: str, message: dict):
        """Send a message to a specific user, whether in lobby or game."""
        ws = self.active_connections.get(uid) or self.game_connections.get(uid)
        if ws:
            try:
                await ws.send_json(message)
            except Exception:
                pass


# Single global instance — shared across all WebSocket connections
lobby_manager = LobbyManager()


# ═══════════════════════════════════════════════════════════════════════════════
#  GAME ROOM STATE (in-memory)
#  Each room stores the board, whose turn it is, and player WebSocket refs.
# ═══════════════════════════════════════════════════════════════════════════════

# rooms dict structure:
# {
#   "abc12345": {
#     "players": {
#       "X": {"uid": "2025101001", "info": {name, elo}, "ws": <WebSocket>},
#       "O": {"uid": "2025101002", "info": {name, elo}, "ws": <WebSocket>}
#     },
#     "board": [None, None, ..., None],  # 9 cells, None = empty
#     "turn": "X"                         # whose turn it is
#   }
# }
rooms: Dict[str, dict] = {}


def check_winner(board: list):
    """
    Check the Tic-Tac-Toe board for a winner or draw.

    Returns:
      (symbol, cells)  → e.g. ("X", [0, 1, 2]) if X won via top row
      (None, [])       → draw (board full, no winner)
      (False, [])      → game still in progress

    WHY server-side validation?
      Phase 3 requirement: "Anti-cheat: Clients must never be trusted
      to update the game state directly. All move validation must happen
      server-side."
    """
    # All possible 3-in-a-row combinations on a 3×3 grid
    winning_combinations = [
        [0, 1, 2], [3, 4, 5], [6, 7, 8],  # rows
        [0, 3, 6], [1, 4, 7], [2, 5, 8],  # columns
        [0, 4, 8], [2, 4, 6]              # diagonals
    ]

    for combo in winning_combinations:
        a, b, c = combo
        if board[a] is not None and board[a] == board[b] == board[c]:
            return board[a], combo  # Winner found

    # No winner — check if board is full (draw)
    if None not in board:
        return None, []  # Draw

    return False, []  # Game continues


async def apply_elo_update(uid_a: str, rating_a: int, score_a: float,
                           uid_b: str, rating_b: int, score_b: float):
    # calc expected win probability
    e_a = 1 / (1 + 10 ** ((rating_b - rating_a) / 400))
    e_b = 1 / (1 + 10 ** ((rating_a - rating_b) / 400))

    # calc new ratings
    new_rating_a = int(round(rating_a + 32 * (score_a - e_a)))
    new_rating_b = int(round(rating_b + 32 * (score_b - e_b)))

    # update MySQL
    try:
        conn = get_mysql_connection()
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET elo_rating = %s WHERE uid = %s", (new_rating_a, uid_a))
        cursor.execute("UPDATE users SET elo_rating = %s WHERE uid = %s", (new_rating_b, uid_b))
        conn.commit()
    except Exception as e:
        logger.error(f"Error updating Elo in MySQL: {e}")
    finally:
        if 'conn' in locals() and conn.is_connected():
            conn.close()

    # update in-memory state
    if uid_a in lobby_manager.user_data:
        lobby_manager.user_data[uid_a]["elo_rating"] = new_rating_a
    if uid_b in lobby_manager.user_data:
        lobby_manager.user_data[uid_b]["elo_rating"] = new_rating_b

    # broadcast lobby update
    await lobby_manager.broadcast_lobby()
    
    return new_rating_a, new_rating_b


# ═══════════════════════════════════════════════════════════════════════════════
#  WEBSOCKET ENDPOINT: /ws/lobby
#  Handles lobby connections, challenges, and matchmaking.
# ═══════════════════════════════════════════════════════════════════════════════

@router.websocket("/ws/lobby")
async def websocket_lobby(websocket: WebSocket):
    """
    Each lobby user maintains ONE persistent WebSocket connection.

    AUTHENTICATION:
      The browser automatically sends cookies with the WebSocket handshake.
      We read the 'session' cookie (set by auth.py during login) and verify
      it using the same itsdangerous serializer.

    MESSAGE TYPES (client → server):
      "send_challenge"    → {to_uid: "..."} — challenge another player
      "respond_challenge" → {from_uid: "...", accepted: true/false}

    MESSAGE TYPES (server → client):
      "session_info"       → your own user info
      "lobby_update"       → full list of online players
      "challenge_received" → someone is challenging you
      "challenge_declined" → your challenge was rejected
      "match_start"        → both accepted, here's the room_id
    """
    # ── Authenticate via session cookie ──
    session_cookie = websocket.cookies.get("session")
    user_info = get_current_user_from_cookie(session_cookie)

    if not user_info:
        # Reject unauthorized connections with policy violation code
        await websocket.close(code=1008)
        return

    user_info["uid"] = str(user_info["uid"])
    uid = user_info["uid"]

    # ── Fetch latest Elo from DB so we don't use stale cookie data ──
    try:
        conn = get_mysql_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT elo_rating FROM users WHERE uid = %s", (uid,))
        res = cursor.fetchone()
        if res:
            user_info["elo_rating"] = res["elo_rating"]
        cursor.close()
        conn.close()
    except Exception:
        pass

    # Register in the lobby — this also broadcasts lobby_update to everyone
    await lobby_manager.connect(websocket, uid, user_info)

    # Send this user their own session info (so the frontend knows who they are)
    await websocket.send_json({"type": "session_info", "payload": user_info})

    try:
        # ── Main message loop ──
        # Keeps running until the client disconnects
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")
            payload = data.get("payload", {})

            if msg_type == "send_challenge":
                # ── User A clicks "Challenge" on User B's card ──
                to_uid = payload.get("to_uid")
                # Forward the challenge to User B's WebSocket
                await lobby_manager.send_to_user(to_uid, {
                    "type": "challenge_received",
                    "payload": {
                        "from_uid": uid,
                        "from_name": user_info["name"]
                    }
                })

            elif msg_type == "respond_challenge":
                # ── User B accepts or declines ──
                from_uid = payload.get("from_uid")
                accepted = payload.get("accepted")

                if accepted:
                    # Generate a short unique room ID for this match
                    room_id = str(uuid.uuid4())[:8]

                    # Create authoritative server-side game state
                    # The accepter plays X (goes first), challenger plays O
                    rooms[room_id] = {
                        "players": {
                            "X": {
                                "uid": uid,
                                "info": user_info,
                                "ws": None  # Will be set when they connect to /ws/game/{room_id}
                            },
                            "O": {
                                "uid": from_uid,
                                "info": lobby_manager.user_data.get(from_uid, {}),
                                "ws": None
                            }
                        },
                        "board": [None] * 9,
                        "turn": "X"
                    }

                    # Tell BOTH players to navigate to the game page
                    for target_uid in [uid, from_uid]:
                        await lobby_manager.send_to_user_anywhere(target_uid, {
                            "type": "match_start",
                            "payload": {"room_id": room_id}
                        })
                else:
                    # Notify the challenger that their challenge was declined
                    await lobby_manager.send_to_user(from_uid, {
                        "type": "challenge_declined",
                        "payload": {}
                    })

    except WebSocketDisconnect:
        # User closed the tab or lost connection
        # LobbyManager.disconnect() handles MySQL is_online sync
        await lobby_manager.disconnect(uid)


# ═══════════════════════════════════════════════════════════════════════════════
#  WEBSOCKET ENDPOINT: /ws/game/{room_id}
#  Handles the actual Tic-Tac-Toe game with server-side state management.
# ═══════════════════════════════════════════════════════════════════════════════

@router.websocket("/ws/game/{room_id}")
async def websocket_game(websocket: WebSocket, room_id: str):
    """
    Each game has TWO WebSocket connections (one per player).
    The room_id comes from the URL, matching what was created during matchmaking.

    STATE ARCHITECTURE (Phase 3 requirement):
      - The server holds the authoritative board array (9 cells).
      - Clients ONLY send desired moves: { cell_index: 4 }
      - The server validates: is it your turn? is the cell empty?
      - After a valid move, the server broadcasts the updated board to BOTH clients.
      - Clients render whatever the server sends — they never modify state themselves.

    MESSAGE TYPES (client → server):
      "join_game"       → initial handshake (room_id is in the URL)
      "make_move"       → {cell_index: 0-8}
      "request_rematch" → reset board and play again

    MESSAGE TYPES (server → client):
      "session_info"          → your user info
      "game_init"             → both players present, game begins
      "board_update"          → new board state after a valid move
      "game_over"             → winner/draw + winning cells
      "opponent_disconnected" → other player left mid-game
    """
    # ── Authenticate ──
    session_cookie = websocket.cookies.get("session")
    user_info = get_current_user_from_cookie(session_cookie)

    if not user_info or room_id not in rooms:
        await websocket.close()
        return

    user_info["uid"] = str(user_info["uid"])
    uid = user_info["uid"]
    room = rooms[room_id]

    # Accept the connection
    await websocket.accept()

    # Tell the client who they are
    await websocket.send_json({"type": "session_info", "payload": user_info})

    # ── Figure out which symbol (X or O) this player is ──
    my_symbol = None
    for sym, player in room["players"].items():
        if player["uid"] == uid:
            my_symbol = sym
            player["ws"] = websocket  # Store their WebSocket reference

    if not my_symbol:
        # This user isn't part of this room — reject them
        await websocket.close(code=1008)
        return
        
    await lobby_manager.join_game(uid, user_info, websocket)

    # ── Check if both players are now connected ──
    # If both have a WebSocket reference, start the game
    both_connected = all(p["ws"] is not None for p in room["players"].values())
    if both_connected:
        # Build the init payload (no WebSocket refs — just UIDs and names)
        init_data = {
            "players": {
                sym: {"uid": p["uid"], "name": p["info"]["name"]}
                for sym, p in room["players"].items()
            },
            "turn": room["turn"]
        }
        # Send game_init to BOTH players
        for p in room["players"].values():
            if p["ws"]:
                await p["ws"].send_json({"type": "game_init", "payload": init_data})

    try:
        # ── Main game message loop ──
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")
            payload = data.get("payload", {})

            if msg_type == "join_game":
                # Already handled above during connection setup
                pass

            elif msg_type == "make_move":
                cell_index = payload.get("cell_index")

                # ── SERVER-SIDE VALIDATION (anti-cheat requirement) ──
                # Check 1: Is it actually this player's turn?
                # Check 2: Is the target cell empty?
                if cell_index is None or cell_index < 0 or cell_index > 8:
                    continue  # Invalid index — ignore silently

                if room["turn"] != my_symbol:
                    continue  # Not your turn — ignore (anti-cheat)

                if room["board"][cell_index] is not None:
                    continue  # Cell already taken — ignore (anti-cheat)

                # ── Apply the move to the AUTHORITATIVE server state ──
                room["board"][cell_index] = my_symbol

                # ── Check for winner or draw ──
                winner, winning_cells = check_winner(room["board"])

                if winner is not False:
                    # Phase 4 Elo updates
                    player_x = room["players"]["X"]
                    player_o = room["players"]["O"]
                    old_elo_x = player_x["info"]["elo_rating"]
                    old_elo_o = player_o["info"]["elo_rating"]
                    
                    if winner == "X":
                        score_x, score_o = 1.0, 0.0
                    elif winner == "O":
                        score_x, score_o = 0.0, 1.0
                    else:
                        score_x, score_o = 0.5, 0.5
                        
                    new_elo_x, new_elo_o = await apply_elo_update(
                        player_x["uid"], old_elo_x, score_x,
                        player_o["uid"], old_elo_o, score_o
                    )
                    
                    # Update in-room info
                    player_x["info"]["elo_rating"] = new_elo_x
                    player_o["info"]["elo_rating"] = new_elo_o

                    # Game is over — broadcast game_over to both players
                    for p in room["players"].values():
                        if p["ws"]:
                            await p["ws"].send_json({
                                "type": "game_over",
                                "payload": {
                                    "board": room["board"],
                                    "winner": winner,
                                    "winning_cells": winning_cells,
                                    "new_rating_x": new_elo_x,
                                    "new_rating_o": new_elo_o,
                                    "diff_x": new_elo_x - old_elo_x,
                                    "diff_o": new_elo_o - old_elo_o
                                }
                            })

                else:
                    # Game continues — switch turns and broadcast new board
                    room["turn"] = "O" if room["turn"] == "X" else "X"
                    for p in room["players"].values():
                        if p["ws"]:
                            await p["ws"].send_json({
                                "type": "board_update",
                                "payload": {
                                    "board": room["board"],
                                    "turn": room["turn"]
                                }
                            })

            elif msg_type == "request_rematch":
                my_player = room["players"][my_symbol]
                other_sym = "O" if my_symbol == "X" else "X"
                other_player = room["players"][other_sym]
                other_uid = other_player["uid"]
                
                other_status = "offline"
                if other_uid in lobby_manager.user_data:
                    other_status = lobby_manager.user_data[other_uid].get("status", "lobby")
                
                other_ws_in_room = other_player.get("ws")
                
                if other_ws_in_room:
                    # Case 2: Opponent is in the game area with you
                    if "rematch_requests" not in room:
                        room["rematch_requests"] = set()
                    room["rematch_requests"].add(uid)

                    await other_ws_in_room.send_json({
                        "type": "rematch_requested",
                        "payload": {"from_name": my_player["info"]["name"]}
                    })

                    if len(room["rematch_requests"]) == 2:
                        # Reset board and start a new game in the same room
                        room["board"] = [None] * 9
                        room["turn"] = "X"
                        room["rematch_requests"].clear()

                        init_data = {
                            "players": {
                                sym: {"uid": p["uid"], "name": p["info"]["name"]}
                                for sym, p in room["players"].items()
                            },
                            "turn": room["turn"]
                        }
                        for p in room["players"].values():
                            if p["ws"]:
                                await p["ws"].send_json({"type": "game_init", "payload": init_data})
                
                elif other_status == "lobby":
                    # Case 1: Opponent is in lobby, send a standard challenge
                    await lobby_manager.send_to_user_anywhere(other_uid, {
                        "type": "challenge_received",
                        "payload": {
                            "from_uid": uid,
                            "from_name": my_player["info"]["name"]
                        }
                    })
                    await websocket.send_json({
                        "type": "rematch_sent_to_lobby",
                        "payload": {}
                    })
                    
                else:
                    # Case 3: Opponent is offline or in another game
                    await websocket.send_json({
                        "type": "opponent_unavailable",
                        "payload": {}
                    })

    except WebSocketDisconnect:
        # ── Player disconnected mid-game ──
        # Phase 4 requirement: detect severed connection, award forfeit victory
        room["players"][my_symbol]["ws"] = None
        other_sym = "O" if my_symbol == "X" else "X"
        other_ws = room["players"][other_sym].get("ws")

        # Check if the game was already over before they disconnected
        winner, _ = check_winner(room["board"])
        game_already_over = (winner is not False) or room.get("forfeited", False)
        
        if not game_already_over:
            room["forfeited"] = True
            # Phase 4: Award forfeit victory and update Elo
            my_player = room["players"][my_symbol]
            other_player = room["players"][other_sym]
            
            old_my_elo = my_player["info"]["elo_rating"]
            old_other_elo = other_player["info"]["elo_rating"]
            
            # Disconnected player (my_symbol) gets 0.0, remaining player gets 1.0
            new_my_elo, new_other_elo = await apply_elo_update(
                my_player["uid"], old_my_elo, 0.0,
                other_player["uid"], old_other_elo, 1.0
            )
            
            my_player["info"]["elo_rating"] = new_my_elo
            other_player["info"]["elo_rating"] = new_other_elo

            if other_ws:
                try:
                    await other_ws.send_json({
                        "type": "opponent_disconnected",
                        "payload": {
                            "new_my_elo": new_other_elo,
                            "diff": new_other_elo - old_other_elo
                        }
                    })
                except Exception:
                    pass  # The other player might have also disconnected
        else:
            if other_ws:
                try:
                    await other_ws.send_json({
                        "type": "opponent_left_room",
                        "payload": {}
                    })
                except Exception:
                    pass
        
        await lobby_manager.leave_game(uid)
