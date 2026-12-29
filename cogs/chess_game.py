"""
cogs/chess_game.py
==================
Cog cờ vua PvE đấu với Stockfish kèm đánh giá nước đi chuẩn kiểu Chess.com.
- Cô lập hoàn toàn với chatbot gốc; cung cấp chốt chặn `should_ignore_message(message)`
  để chatbot không trả lời nhầm khi người dùng reply vào bàn cờ hoặc nhắn trong thread cờ.
- Ưu tiên gọi API miễn phí `stockfish.online` (không cần token, 0% CPU/RAM server),
  kèm timeout + fallback (Stockfish local giới hạn Threads=1, Hash=16MB nếu có ->
  Minimax alpha-beta thuần Python trong executor để không bao giờ treo/văng lỗi).
- Render ảnh bàn cờ trong RAM (io.BytesIO) bằng thuần Pillow (không cairosvg,
  không lưu file tạm ra ổ cứng, vẽ quân cờ vector supersampling 2x chạy mượt cả Windows & Linux).
- Xử lý triệt để giới hạn <= 25 options của Discord Select Menu (tự phân trang khi quân Hậu > 25 nước),
  asyncio.Lock riêng từng ván + cooldown edit chống Rate Limit 429, và tự dọn RAM + gỡ chặn sau 15 phút bỏ dở.
"""

from __future__ import annotations

import asyncio
import io
import math
import os
import random
import shutil
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

import aiohttp
import chess
import chess.engine
import discord
from discord import app_commands
from discord.ext import commands, tasks
from PIL import Image, ImageDraw, ImageFont

# ==============================================================================
# 1. CẤU HÌNH CHUNG & HẰNG SỐ
# ==============================================================================
STOCKFISH_API_URL = os.getenv(
    "STOCKFISH_API_URL", "https://stockfish.online/api/s/v2.php"
)
STOCKFISH_API_TIMEOUT = float(os.getenv("STOCKFISH_API_TIMEOUT", "8.0"))
STOCKFISH_LOCAL_PATH = os.getenv("STOCKFISH_PATH", "").strip()
LOCAL_ENGINE_THREADS = 1
LOCAL_ENGINE_HASH_MB = 16
LOCAL_ENGINE_IDLE_SECONDS = 60.0

EVAL_DEPTH = 11               # Độ sâu đánh giá nước đi trên stockfish.online (tối đa 15)
GAME_IDLE_TIMEOUT = 900.0     # 15 phút bỏ dở -> tự dọn RAM & gỡ ID khỏi danh sách chặn
MIN_EDIT_INTERVAL = 1.2       # Cooldown tối thiểu giữa 2 lần edit tin nhắn (chống 429)
MAX_CONCURRENT_GAMES = 50     # Giới hạn số ván đồng thời để bảo vệ RAM
SELECT_MAX_OPTIONS = 25       # Giới hạn cứng của Discord API cho Select Menu

SAFE_MENTIONS = discord.AllowedMentions.none()

DIFFICULTY_CONFIG = {
    "easy": {
        "label": "Dễ (~800 ELO)",
        "api_depth": 1,
        "local_skill": 1,
        "local_time": 0.08,
        "noise_chance": 0.45,
        "minimax_depth": 1,
    },
    "medium": {
        "label": "Trung bình (~1300 ELO)",
        "api_depth": 5,
        "local_skill": 7,
        "local_time": 0.15,
        "noise_chance": 0.18,
        "minimax_depth": 2,
    },
    "hard": {
        "label": "Khó (~1800 ELO)",
        "api_depth": 9,
        "local_skill": 14,
        "local_time": 0.25,
        "noise_chance": 0.0,
        "minimax_depth": 2,
    },
    "master": {
        "label": "Cao thủ (~2400+ ELO)",
        "api_depth": 13,
        "local_skill": 20,
        "local_time": 0.40,
        "noise_chance": 0.0,
        "minimax_depth": 3,
    },
}

PIECE_NAMES_VI = {
    chess.PAWN: "Tốt",
    chess.KNIGHT: "Mã",
    chess.BISHOP: "Tượng",
    chess.ROOK: "Xe",
    chess.QUEEN: "Hậu",
    chess.KING: "Vua",
}

PIECE_SYMBOL = {
    chess.PAWN: "♟",
    chess.KNIGHT: "♞",
    chess.BISHOP: "♝",
    chess.ROOK: "♜",
    chess.QUEEN: "♛",
    chess.KING: "♚",
}

PIECE_VALUES = {
    chess.PAWN: 100,
    chess.KNIGHT: 320,
    chess.BISHOP: 330,
    chess.ROOK: 500,
    chess.QUEEN: 900,
    chess.KING: 20000,
}

# Các khai cuộc kinh điển (prefix UCI) để nhận diện nhanh nước đi Khai cuộc (Book)
BOOK_OPENING_PREFIXES = {
    ("e2e4",), ("d2d4",), ("c2c4",), ("g1f3",),
    ("e2e4", "e7e5"), ("e2e4", "c7c5"), ("e2e4", "e7e6"), ("e2e4", "c7c6"),
    ("e2e4", "d7d5"), ("e2e4", "g8f6"), ("e2e4", "d7d6"), ("e2e4", "g7g6"),
    ("d2d4", "d7d5"), ("d2d4", "g8f6"), ("d2d4", "e7e6"), ("d2d4", "f7f5"),
    ("c2c4", "e7e5"), ("c2c4", "g8f6"), ("c2c4", "c7c5"),
    ("e2e4", "e7e5", "g1f3"), ("e2e4", "e7e5", "f1c4"), ("e2e4", "e7e5", "b1c3"),
    ("e2e4", "e7e5", "f2f4"), ("e2e4", "e7e5", "d2d4"),
    ("e2e4", "e7e5", "g1f3", "b8c6"), ("e2e4", "e7e5", "g1f3", "g8f6"),
    ("e2e4", "e7e5", "g1f3", "b8c6", "f1b5"), ("e2e4", "e7e5", "g1f3", "b8c6", "f1c4"),
    ("e2e4", "e7e5", "g1f3", "b8c6", "d2d4"),
    ("e2e4", "c7c5", "g1f3"), ("e2e4", "c7c5", "b1c3"), ("e2e4", "c7c5", "c2c3"),
    ("e2e4", "c7c5", "g1f3", "d7d6"), ("e2e4", "c7c5", "g1f3", "b8c6"),
    ("e2e4", "c7c5", "g1f3", "e7e6"),
    ("d2d4", "d7d5", "c2c4"), ("d2d4", "d7d5", "g1f3"), ("d2d4", "d7d5", "c1f4"),
    ("d2d4", "d7d5", "c2c4", "e7e6"), ("d2d4", "d7d5", "c2c4", "c7c6"),
    ("d2d4", "g8f6", "c2c4"), ("d2d4", "g8f6", "g1f3"), ("d2d4", "g8f6", "c1f4"),
    ("d2d4", "g8f6", "c2c4", "g7g6"), ("d2d4", "g8f6", "c2c4", "e7e6"),
}

# Bảng phân loại nước đi chuẩn kiểu Chess.com
CLASSIFICATION_META = {
    "brilliant": {
        "name": "Thiên tài",
        "symbol": "!!",
        "emoji": "💎",
        "badge_bg": (27, 172, 166),    # Teal
        "badge_fg": (255, 255, 255),
    },
    "great": {
        "name": "Tuyệt vời",
        "symbol": "!",
        "emoji": "🔷",
        "badge_bg": (92, 139, 176),    # Steel blue
        "badge_fg": (255, 255, 255),
    },
    "best": {
        "name": "Tốt nhất",
        "symbol": "★",
        "emoji": "⭐",
        "badge_bg": (129, 182, 76),    # Chess.com green
        "badge_fg": (255, 255, 255),
    },
    "excellent": {
        "name": "Xuất sắc",
        "symbol": "✓",
        "emoji": "✅",
        "badge_bg": (150, 188, 75),
        "badge_fg": (255, 255, 255),
    },
    "good": {
        "name": "Tốt",
        "symbol": "●",
        "emoji": "👍",
        "badge_bg": (150, 175, 139),
        "badge_fg": (255, 255, 255),
    },
    "book": {
        "name": "Khai cuộc",
        "symbol": "B",
        "emoji": "📖",
        "badge_bg": (168, 136, 101),   # Book brown
        "badge_fg": (255, 255, 255),
    },
    "inaccuracy": {
        "name": "Không chính xác",
        "symbol": "?!",
        "emoji": "⚠️",
        "badge_bg": (247, 198, 49),    # Yellow
        "badge_fg": (35, 35, 35),
    },
    "mistake": {
        "name": "Sai lầm",
        "symbol": "?",
        "emoji": "❌",
        "badge_bg": (230, 145, 44),    # Orange
        "badge_fg": (255, 255, 255),
    },
    "blunder": {
        "name": "Ngớ ngẩn",
        "symbol": "??",
        "emoji": "💀",
        "badge_bg": (202, 52, 49),     # Red
        "badge_fg": (255, 255, 255),
    },
}

# ==============================================================================
# 2. DATA MODELS & ĐÁNH GIÁ NƯỚC ĐI KIỂU CHESS.COM
# ==============================================================================
@dataclass
class EngineEval:
    """Kết quả phân tích một thế cờ (luôn quy đổi theo góc nhìn quân Trắng)."""
    cp: Optional[int] = 0          # Centipawns (+ lợi thế Trắng, - lợi thế Đen)
    mate: Optional[int] = None     # Số nước chiếu hết (+ Trắng chiếu hết, - Đen chiếu hết)
    best_move_uci: Optional[str] = None
    source: str = "stockfish.online"

    def format_score(self) -> str:
        if self.mate is not None:
            if self.mate == 0:
                return "#"
            sign = "+" if self.mate > 0 else "-"
            return f"{sign}M{abs(self.mate)}"
        val = (self.cp or 0) / 100.0
        return f"{val:+.2f}"

    def win_percent_white(self) -> float:
        """Quy đổi điểm thế cờ sang % xác suất thắng của Trắng (0..100) kiểu Chess.com/Lichess."""
        if self.mate is not None:
            if self.mate > 0:
                return 100.0
            if self.mate < 0:
                return 0.0
            if (self.cp or 0) > 0:
                return 100.0
            if (self.cp or 0) < 0:
                return 0.0
            return 50.0
        cp = max(-2000, min(2000, self.cp or 0))
        return 50.0 + 50.0 * (2.0 / (1.0 + math.exp(-0.00368208 * cp)) - 1.0)

    def win_percent_for(self, color: chess.Color) -> float:
        w = self.win_percent_white()
        return w if color == chess.WHITE else (100.0 - w)


@dataclass
class MoveReview:
    san: str
    uci: str
    classification: str
    accuracy: float
    win_drop: float
    best_san: Optional[str] = None
    eval_after: Optional[EngineEval] = None


def _material_balance(board: chess.Board, color: chess.Color) -> int:
    total = 0
    for pt in (chess.PAWN, chess.KNIGHT, chess.BISHOP, chess.ROOK, chess.QUEEN):
        total += len(board.pieces(pt, color)) * PIECE_VALUES[pt]
        total -= len(board.pieces(pt, not color)) * PIECE_VALUES[pt]
    return total


def _is_likely_sacrifice(board_before: chess.Board, move: chess.Move, color: chess.Color) -> bool:
    """Kiểm tra nước đi có hy sinh quân vào ô bị đối phương kiểm soát (không phải ăn đổi ngang)."""
    moving_piece = board_before.piece_at(move.from_square)
    if moving_piece is None or moving_piece.piece_type in (chess.PAWN, chess.KING):
        return False
    captured = board_before.piece_at(move.to_square)
    captured_val = PIECE_VALUES[captured.piece_type] if captured else 0
    moving_val = PIECE_VALUES[moving_piece.piece_type]
    if moving_val - captured_val < 200:
        return False

    temp = board_before.copy(stack=False)
    temp.push(move)
    # Nếu đối phương tấn công ô đích (và không phải chiếu hết ngay lập tức)
    if not temp.is_checkmate() and temp.is_attacked_by(not color, move.to_square):
        return True
    return False


def classify_player_move(
    board_before: chess.Board,
    move: chess.Move,
    san: str,
    player_color: chess.Color,
    eval_before: EngineEval,
    eval_after: EngineEval,
    move_history_uci: List[str],
) -> MoveReview:
    """Phân loại nước đi kiểu Chess.com dựa trên độ sụt Win% + ngữ cảnh chiến thuật."""
    # Kiểm tra nước chiếu hết trực tiếp -> luôn là Tốt nhất
    board_after = board_before.copy(stack=False)
    board_after.push(move)

    best_san = None
    if eval_before.best_move_uci:
        try:
            bm = chess.Move.from_uci(eval_before.best_move_uci)
            if bm in board_before.legal_moves:
                best_san = board_before.san(bm)
        except Exception:
            best_san = None

    if board_after.is_checkmate():
        return MoveReview(
            san=san,
            uci=move.uci(),
            classification="best",
            accuracy=100.0,
            win_drop=0.0,
            best_san=san,
            eval_after=eval_after,
        )

    # Kiểm tra sách khai cuộc (Book) trong 5 nước đầu
    if len(move_history_uci) <= 5 and tuple(move_history_uci) in BOOK_OPENING_PREFIXES:
        return MoveReview(
            san=san,
            uci=move.uci(),
            classification="book",
            accuracy=100.0,
            win_drop=0.0,
            best_san=best_san,
            eval_after=eval_after,
        )

    win_before = eval_before.win_percent_for(player_color)
    win_after = eval_after.win_percent_for(player_color)
    win_drop = max(0.0, win_before - win_after)

    # Độ chính xác nước đi theo công thức chuẩn Chess.com/Lichess
    accuracy = 103.1668 * math.exp(-0.04354 * win_drop) - 3.1669
    accuracy = max(0.0, min(100.0, accuracy))

    is_engine_best = (
        eval_before.best_move_uci is not None
        and move.uci() == eval_before.best_move_uci
    )

    # Xử lý các tình huống Mate đặc biệt
    had_forced_mate = (
        eval_before.mate is not None
        and ((player_color == chess.WHITE and eval_before.mate > 0)
             or (player_color == chess.BLACK and eval_before.mate < 0))
    )
    still_has_mate = (
        eval_after.mate is not None
        and ((player_color == chess.WHITE and eval_after.mate > 0)
             or (player_color == chess.BLACK and eval_after.mate < 0))
    )
    walked_into_mate = (
        eval_after.mate is not None
        and ((player_color == chess.WHITE and eval_after.mate < 0)
             or (player_color == chess.BLACK and eval_after.mate > 0))
    )
    was_being_mated = (
        eval_before.mate is not None
        and ((player_color == chess.WHITE and eval_before.mate < 0)
             or (player_color == chess.BLACK and eval_before.mate > 0))
    )

    if walked_into_mate and not was_being_mated:
        cls = "blunder"
        accuracy = min(accuracy, 10.0)
    elif had_forced_mate and not still_has_mate:
        cls = "blunder" if win_after < 75.0 else "mistake"
    elif (
        _is_likely_sacrifice(board_before, move, player_color)
        and win_drop <= 2.5
        and win_after >= 45.0
        and win_before < 92.0
    ):
        cls = "brilliant"
        accuracy = max(accuracy, 99.0)
    elif (is_engine_best or win_drop <= 0.8) and was_being_mated and not walked_into_mate:
        cls = "great"
        accuracy = max(accuracy, 98.0)
    elif is_engine_best or win_drop <= 1.2:
        cls = "best"
        if is_engine_best:
            accuracy = max(accuracy, 98.0)
    elif win_drop <= 3.5:
        cls = "excellent"
    elif win_drop <= 7.0:
        cls = "good"
    elif win_drop <= 13.0:
        cls = "inaccuracy"
    elif win_drop <= 23.0:
        cls = "mistake"
    else:
        cls = "blunder"

    return MoveReview(
        san=san,
        uci=move.uci(),
        classification=cls,
        accuracy=accuracy,
        win_drop=win_drop,
        best_san=best_san if best_san != san else None,
        eval_after=eval_after,
    )


# ==============================================================================
# 3. ENGINE 3 TẦNG: STOCKFISH.ONLINE API -> LOCAL STOCKFISH -> MINIMAX FALLBACK
# ==============================================================================
# Bảng điểm vị trí đơn giản hóa (Piece-Square Tables) cho fallback thuần Python
_PST_PAWN = [
     0,  0,  0,  0,  0,  0,  0,  0,
    50, 50, 50, 50, 50, 50, 50, 50,
    10, 10, 20, 30, 30, 20, 10, 10,
     5,  5, 10, 25, 25, 10,  5,  5,
     0,  0,  0, 22, 22,  0,  0,  0,
     5, -5,-10,  0,  0,-10, -5,  5,
     5, 10, 10,-20,-20, 10, 10,  5,
     0,  0,  0,  0,  0,  0,  0,  0,
]
_PST_KNIGHT = [
   -50,-40,-30,-30,-30,-30,-40,-50,
   -40,-20,  0,  0,  0,  0,-20,-40,
   -30,  0, 10, 15, 15, 10,  0,-30,
   -30,  5, 15, 20, 20, 15,  5,-30,
   -30,  0, 15, 20, 20, 15,  0,-30,
   -30,  5, 10, 15, 15, 10,  5,-30,
   -40,-20,  0,  5,  5,  0,-20,-40,
   -50,-40,-30,-30,-30,-30,-40,-50,
]
_PST_BISHOP = [
   -20,-10,-10,-10,-10,-10,-10,-20,
   -10,  0,  0,  0,  0,  0,  0,-10,
   -10,  0,  5, 10, 10,  5,  0,-10,
   -10,  5,  5, 10, 10,  5,  5,-10,
   -10,  0, 10, 10, 10, 10,  0,-10,
   -10, 10, 10, 10, 10, 10, 10,-10,
   -10,  5,  0,  0,  0,  0,  5,-10,
   -20,-10,-10,-10,-10,-10,-10,-20,
]
_PST_ROOK = [
     0,  0,  0,  0,  0,  0,  0,  0,
     5, 10, 10, 10, 10, 10, 10,  5,
    -5,  0,  0,  0,  0,  0,  0, -5,
    -5,  0,  0,  0,  0,  0,  0, -5,
    -5,  0,  0,  0,  0,  0,  0, -5,
    -5,  0,  0,  0,  0,  0,  0, -5,
    -5,  0,  0,  0,  0,  0,  0, -5,
     0,  0,  0,  5,  5,  0,  0,  0,
]
_PST_QUEEN = [
   -20,-10,-10, -5, -5,-10,-10,-20,
   -10,  0,  0,  0,  0,  0,  0,-10,
   -10,  0,  5,  5,  5,  5,  0,-10,
    -5,  0,  5,  5,  5,  5,  0, -5,
     0,  0,  5,  5,  5,  5,  0, -5,
   -10,  5,  5,  5,  5,  5,  0,-10,
   -10,  0,  5,  0,  0,  0,  0,-10,
   -20,-10,-10, -5, -5,-10,-10,-20,
]
_PST_KING = [
   -30,-40,-40,-50,-50,-40,-40,-30,
   -30,-40,-40,-50,-50,-40,-40,-30,
   -30,-40,-40,-50,-50,-40,-40,-30,
   -30,-40,-40,-50,-50,-40,-40,-30,
   -20,-30,-30,-40,-40,-30,-30,-20,
   -10,-20,-20,-20,-20,-20,-20,-10,
    20, 20,  0,  0,  0,  0, 20, 20,
    20, 30, 10,  0,  0, 10, 30, 20,
]
_PST_BY_TYPE = {
    chess.PAWN: _PST_PAWN,
    chess.KNIGHT: _PST_KNIGHT,
    chess.BISHOP: _PST_BISHOP,
    chess.ROOK: _PST_ROOK,
    chess.QUEEN: _PST_QUEEN,
    chess.KING: _PST_KING,
}


def _static_eval_white(board: chess.Board) -> int:
    """Đánh giá tĩnh theo góc nhìn Trắng (centipawns)."""
    if board.is_checkmate():
        return -30000 if board.turn == chess.WHITE else 30000
    if board.is_stalemate() or board.is_insufficient_material():
        return 0
    score = 0
    for sq, piece in board.piece_map().items():
        val = PIECE_VALUES[piece.piece_type]
        pst = _PST_BY_TYPE[piece.piece_type]
        idx = (7 - chess.square_rank(sq)) * 8 + chess.square_file(sq)
        if piece.color == chess.WHITE:
            score += val + pst[idx]
        else:
            mirror_idx = chess.square_rank(sq) * 8 + chess.square_file(sq)
            score -= val + pst[mirror_idx]
    return score


def _order_moves(board: chess.Board) -> List[chess.Move]:
    def _key(m: chess.Move) -> int:
        s = 0
        if board.is_capture(m):
            vic = board.piece_at(m.to_square)
            atk = board.piece_at(m.from_square)
            s += 10 * PIECE_VALUES.get(vic.piece_type if vic else chess.PAWN, 100)
            s -= PIECE_VALUES.get(atk.piece_type if atk else chess.PAWN, 100)
        if m.promotion:
            s += PIECE_VALUES.get(m.promotion, 0)
        return s

    moves = list(board.legal_moves)
    moves.sort(key=_key, reverse=True)
    return moves


def _negamax(board: chess.Board, depth: int, alpha: int, beta: int, sign: int) -> int:
    if depth == 0 or board.is_game_over():
        return sign * _static_eval_white(board)
    best = -999999
    for mv in _order_moves(board):
        board.push(mv)
        val = -_negamax(board, depth - 1, -beta, -alpha, -sign)
        board.pop()
        if val > best:
            best = val
        if val > alpha:
            alpha = val
        if alpha >= beta:
            break
    return best


def _fallback_minimax_sync(fen: str, depth: int = 2) -> EngineEval:
    """Fallback thuần Python chạy trong thread riêng để không block event loop."""
    board = chess.Board(fen)
    if board.is_game_over():
        if board.is_checkmate():
            white_won = board.turn == chess.BLACK
            return EngineEval(
                cp=10000 if white_won else -10000,
                mate=0,
                best_move_uci=None,
                source="local-fallback",
            )
        return EngineEval(cp=0, mate=None, best_move_uci=None, source="local-fallback")

    sign = 1 if board.turn == chess.WHITE else -1
    best_move = None
    best_score = -999999
    alpha = -999999
    beta = 999999

    scored: List[Tuple[int, chess.Move]] = []
    for mv in _order_moves(board):
        board.push(mv)
        val = -_negamax(board, max(0, depth - 1), -beta, -alpha, -sign)
        board.pop()
        scored.append((val, mv))
        if val > best_score:
            best_score = val
            best_move = mv
        if val > alpha:
            alpha = val

    # Chọn ngẫu nhiên trong nhóm các nước gần tốt nhất nếu điểm bằng nhau
    top_moves = [m for sc, m in scored if sc >= best_score - 10]
    chosen = random.choice(top_moves) if top_moves else best_move

    white_cp = best_score * sign
    mate = None
    if abs(white_cp) > 25000:
        mate = 1 if white_cp > 0 else -1
        white_cp = None

    return EngineEval(
        cp=white_cp,
        mate=mate,
        best_move_uci=chosen.uci() if chosen else None,
        source="local-fallback",
    )


def _pick_noisy_move_sync(fen: str) -> Optional[str]:
    """Tạo nước đi "nhân tính" (dễ mắc lỗi nhẹ) cho cấp độ Dễ / Trung bình."""
    board = chess.Board(fen)
    legal = list(board.legal_moves)
    if not legal:
        return None
    sign = 1 if board.turn == chess.WHITE else -1
    scored: List[Tuple[int, chess.Move]] = []
    for mv in legal:
        board.push(mv)
        sc = sign * _static_eval_white(board) + random.randint(-90, 90)
        board.pop()
        scored.append((sc, mv))
    scored.sort(key=lambda x: x[0], reverse=True)
    top_k = scored[: min(4, len(scored))]
    return random.choice(top_k)[1].uci()


class StockfishService:
    """
    Quản lý truy vấn Stockfish tối ưu tài nguyên:
    1. Ưu tiên API miễn phí `stockfish.online` (aiohttp session tái sử dụng, timeout chặt).
    2. Fallback Stockfish local (nếu cấu hình STOCKFISH_PATH hoặc có sẵn trong PATH) với
       giới hạn cứng Threads=1, Hash=16MB và tự đóng tiến trình sau idle / lỗi / unload.
    3. Fallback cuối cùng: Minimax thuần Python (không bao giờ lỗi mạng hay crash).
    """

    def __init__(self) -> None:
        self._session: Optional[aiohttp.ClientSession] = None
        self._local_lock = asyncio.Lock()
        self._local_transport = None
        self._local_engine: Optional[chess.engine.UciProtocol] = None
        self._local_last_used: float = 0.0
        self._local_binary: Optional[str] = self._detect_local_binary()

    @staticmethod
    def _detect_local_binary() -> Optional[str]:
        if STOCKFISH_LOCAL_PATH and os.path.isfile(STOCKFISH_LOCAL_PATH):
            return STOCKFISH_LOCAL_PATH
        for name in ("stockfish", "stockfish.exe", "stockfish-ubuntu-x86-64"):
            found = shutil.which(name)
            if found:
                return found
        return None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(
                total=STOCKFISH_API_TIMEOUT,
                connect=min(4.0, STOCKFISH_API_TIMEOUT),
            )
            self._session = aiohttp.ClientSession(
                timeout=timeout,
                headers={"User-Agent": "ReimuDiscordChessBot/1.0"},
            )
        return self._session

    async def close_local_engine(self) -> None:
        """Đóng tiến trình Stockfish local an toàn, tránh rò rỉ tiến trình zombie."""
        engine = self._local_engine
        transport = self._local_transport
        self._local_engine = None
        self._local_transport = None
        if engine is not None:
            try:
                await asyncio.wait_for(engine.quit(), timeout=3.0)
            except Exception:
                pass
        if transport is not None:
            try:
                transport.close()
            except Exception:
                pass

    async def cleanup_idle_local_engine(self) -> None:
        if self._local_engine is None:
            return
        if time.monotonic() - self._local_last_used > LOCAL_ENGINE_IDLE_SECONDS:
            async with self._local_lock:
                if (
                    self._local_engine is not None
                    and time.monotonic() - self._local_last_used > LOCAL_ENGINE_IDLE_SECONDS
                ):
                    await self.close_local_engine()

    async def close(self) -> None:
        async with self._local_lock:
            await self.close_local_engine()
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    async def _query_online_api(self, fen: str, depth: int) -> Optional[EngineEval]:
        depth = max(1, min(15, int(depth)))
        try:
            session = await self._get_session()
            params = {"fen": fen, "depth": str(depth)}
            async with session.get(STOCKFISH_API_URL, params=params) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None
        except Exception:
            return None

        if not isinstance(data, dict) or not data.get("success"):
            return None

        best_uci = None
        raw_best = str(data.get("bestmove") or "").strip()
        if raw_best:
            parts = raw_best.split()
            if len(parts) >= 2 and parts[0].lower() == "bestmove":
                best_uci = parts[1]
            elif len(parts) == 1 and len(parts[0]) in (4, 5):
                best_uci = parts[0]
        if best_uci in ("(none)", "none", "0000"):
            best_uci = None

        mate_val = data.get("mate")
        mate_int: Optional[int] = None
        if mate_val is not None:
            try:
                mate_int = int(mate_val)
            except (TypeError, ValueError):
                mate_int = None

        cp_int: Optional[int] = None
        eval_val = data.get("evaluation")
        if eval_val is not None and mate_int is None:
            try:
                cp_int = int(round(float(eval_val) * 100))
            except (TypeError, ValueError):
                cp_int = 0

        return EngineEval(
            cp=cp_int,
            mate=mate_int,
            best_move_uci=best_uci,
            source="stockfish.online",
        )

    async def _query_local_engine(
        self, fen: str, time_limit: float = 0.2, skill: Optional[int] = None
    ) -> Optional[EngineEval]:
        if not self._local_binary:
            return None

        async with self._local_lock:
            try:
                if self._local_engine is None:
                    transport, engine = await asyncio.wait_for(
                        chess.engine.popen_uci(self._local_binary),
                        timeout=5.0,
                    )
                    self._local_transport = transport
                    self._local_engine = engine
                    opts = {}
                    if "Threads" in engine.options:
                        opts["Threads"] = LOCAL_ENGINE_THREADS
                    if "Hash" in engine.options:
                        opts["Hash"] = LOCAL_ENGINE_HASH_MB
                    if opts:
                        await engine.configure(opts)

                engine = self._local_engine
                if skill is not None and "Skill Level" in engine.options:
                    await engine.configure({"Skill Level": max(0, min(20, int(skill)))})

                board = chess.Board(fen)
                info = await asyncio.wait_for(
                    engine.analyse(board, chess.engine.Limit(time=time_limit)),
                    timeout=max(4.0, time_limit + 3.0),
                )
                self._local_last_used = time.monotonic()

                pv = info.get("pv") or []
                best_uci = pv[0].uci() if pv else None
                score_obj = info.get("score")
                cp_int: Optional[int] = 0
                mate_int: Optional[int] = None
                if score_obj is not None:
                    white_sc = score_obj.white()
                    if white_sc.is_mate():
                        mate_int = white_sc.mate()
                        cp_int = None
                    else:
                        cp_int = white_sc.score()

                return EngineEval(
                    cp=cp_int,
                    mate=mate_int,
                    best_move_uci=best_uci,
                    source="stockfish-local",
                )
            except Exception:
                await self.close_local_engine()
                return None

    async def evaluate(self, board: chess.Board, depth: int = EVAL_DEPTH) -> EngineEval:
        """Phân tích thế cờ (luôn trả về kết quả hợp lệ nhờ fallback 3 tầng)."""
        if board.is_checkmate():
            white_won = board.turn == chess.BLACK
            return EngineEval(
                cp=10000 if white_won else -10000,
                mate=0,
                best_move_uci=None,
                source="rules",
            )
        if board.is_game_over():
            return EngineEval(cp=0, mate=None, best_move_uci=None, source="rules")

        fen = board.fen()

        res = await self._query_online_api(fen, depth=depth)
        if res is not None:
            return res

        res = await self._query_local_engine(fen, time_limit=0.25, skill=20)
        if res is not None:
            return res

        return await asyncio.to_thread(_fallback_minimax_sync, fen, 2)

    async def choose_bot_move(
        self,
        board: chess.Board,
        difficulty: str,
        precomputed_eval: Optional[EngineEval] = None,
    ) -> Tuple[Optional[chess.Move], str]:
        """Chọn nước đi cho AI theo cấp độ khó."""
        legal = list(board.legal_moves)
        if not legal:
            return None, "rules"

        cfg = DIFFICULTY_CONFIG.get(difficulty, DIFFICULTY_CONFIG["medium"])
        fen = board.fen()

        # Với Dễ/Trung bình: thỉnh thoảng chọn nước đi "nhân tính" để người chơi mới có cơ hội thắng
        if cfg["noise_chance"] > 0 and random.random() < cfg["noise_chance"]:
            noisy_uci = await asyncio.to_thread(_pick_noisy_move_sync, fen)
            if noisy_uci:
                mv = chess.Move.from_uci(noisy_uci)
                if mv in board.legal_moves:
                    return mv, f"stockfish.online ({cfg['label']})"

        # Tận dụng kết quả đánh giá vừa gọi nếu độ khó cao (tiết kiệm 1 request API!)
        if (
            precomputed_eval is not None
            and precomputed_eval.best_move_uci
            and difficulty in ("hard", "master")
            and cfg["api_depth"] <= EVAL_DEPTH
        ):
            try:
                mv = chess.Move.from_uci(precomputed_eval.best_move_uci)
                if mv in board.legal_moves:
                    return mv, precomputed_eval.source
            except Exception:
                pass

        # Tầng 1: stockfish.online API
        res = await self._query_online_api(fen, depth=cfg["api_depth"])
        if res is not None and res.best_move_uci:
            try:
                mv = chess.Move.from_uci(res.best_move_uci)
                if mv in board.legal_moves:
                    return mv, res.source
            except Exception:
                pass

        # Tầng 2: Local Stockfish (nếu có)
        res = await self._query_local_engine(
            fen, time_limit=cfg["local_time"], skill=cfg["local_skill"]
        )
        if res is not None and res.best_move_uci:
            try:
                mv = chess.Move.from_uci(res.best_move_uci)
                if mv in board.legal_moves:
                    return mv, res.source
            except Exception:
                pass

        # Tầng 3: Fallback Minimax thuần Python
        res = await asyncio.to_thread(_fallback_minimax_sync, fen, cfg["minimax_depth"])
        if res.best_move_uci:
            try:
                mv = chess.Move.from_uci(res.best_move_uci)
                if mv in board.legal_moves:
                    return mv, res.source
            except Exception:
                pass

        return random.choice(legal), "random-fallback"


# ==============================================================================
# 4. BỘ RENDER BÀN CỜ THUẦN PILLOW TRONG RAM (KHÔNG CAIROSVG, KHÔNG FILE TẠM)
# ==============================================================================
class PillowBoardRenderer:
    """
    Vẽ bàn cờ Chess.com style + Thanh Eval Bar + Chấm nước đi hợp lệ +
    Huy hiệu đánh giá nước đi + Mũi tên gợi ý hoàn toàn bằng Pillow trong RAM.
    Quân cờ được vẽ vector 2x supersampling rồi nén LANCZOS và cache sẵn (chỉ ~300 KB RAM),
    đảm bảo sắc nét 100% trên cả Windows và Linux mà không cần font ký hiệu cờ Unicode.
    """

    SQ_SIZE = 76
    EVAL_BAR_W = 30
    BOARD_PX = SQ_SIZE * 8           # 608 px
    IMG_W = EVAL_BAR_W + BOARD_PX    # 638 px
    IMG_H = BOARD_PX                 # 608 px

    # Bảng màu Chess.com classic green
    LIGHT_SQ = (238, 238, 210)
    DARK_SQ = (118, 150, 86)
    LAST_LIGHT = (246, 246, 105)
    LAST_DARK = (186, 202, 43)
    SEL_LIGHT = (187, 203, 244)
    SEL_DARK = (112, 148, 212)
    CHECK_BG = (232, 74, 65)

    def __init__(self) -> None:
        self._piece_sprites: Dict[Tuple[int, bool], Image.Image] = {}
        self._font_coord = self._load_font(14, bold=True)
        self._font_eval = self._load_font(11, bold=True)
        self._font_badge = self._load_font(14, bold=True)
        self._build_piece_cache()

    @staticmethod
    def _load_font(size: int, bold: bool = True) -> ImageFont.ImageFont:
        candidates = (
            [
                "DejaVuSans-Bold.ttf",
                "LiberationSans-Bold.ttf",
                "arialbd.ttf",
                "Arial Bold.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
                "C:/Windows/Fonts/arialbd.ttf",
                "C:/Windows/Fonts/segoeui.ttf",
            ]
            if bold
            else [
                "DejaVuSans.ttf",
                "LiberationSans-Regular.ttf",
                "arial.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                "C:/Windows/Fonts/arial.ttf",
            ]
        )
        for path in candidates:
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
        try:
            return ImageFont.load_default(size=size)
        except TypeError:
            return ImageFont.load_default()

    def _build_piece_cache(self) -> None:
        """Render trước 12 sprite quân cờ ở độ phân giải 2x rồi downscale mượt."""
        for color in (chess.WHITE, chess.BLACK):
            for ptype in (
                chess.PAWN,
                chess.ROOK,
                chess.KNIGHT,
                chess.BISHOP,
                chess.QUEEN,
                chess.KING,
            ):
                self._piece_sprites[(ptype, color)] = self._draw_piece_sprite(
                    ptype, color, self.SQ_SIZE
                )

    @staticmethod
    def _draw_piece_sprite(
        piece_type: int, color: chess.Color, target_size: int
    ) -> Image.Image:
        S = target_size * 2  # Supersample 2x để chống răng cưa cực mịn
        img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)

        def pt(x: float, y: float) -> Tuple[float, float]:
            return (x * S, y * S)

        def poly(coords: List[Tuple[float, float]]) -> List[Tuple[float, float]]:
            return [(x * S, y * S) for x, y in coords]

        def box(x0: float, y0: float, x1: float, y1: float) -> List[float]:
            return [x0 * S, y0 * S, x1 * S, y1 * S]

        if color == chess.WHITE:
            fill = (252, 252, 248, 255)
            outline = (32, 32, 32, 255)
            accent = (55, 55, 55, 255)
        else:
            fill = (36, 36, 38, 255)
            outline = (16, 16, 18, 255)
            accent = (232, 232, 232, 255)

        w_out = max(3, int(S * 0.032))
        w_acc = max(2, int(S * 0.022))

        # Đổ bóng nhẹ phía dưới chân quân cờ
        shadow_layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        sd = ImageDraw.Draw(shadow_layer)
        sd.ellipse(box(0.18, 0.81, 0.82, 0.92), fill=(0, 0, 0, 62))
        img.alpha_composite(shadow_layer)

        if piece_type == chess.PAWN:
            # Đế & thân tốt
            d.rounded_rectangle(
                box(0.23, 0.78, 0.77, 0.88), radius=S * 0.04,
                fill=fill, outline=outline, width=w_out,
            )
            d.rounded_rectangle(
                box(0.29, 0.71, 0.71, 0.79), radius=S * 0.03,
                fill=fill, outline=outline, width=w_out,
            )
            d.polygon(
                poly([(0.34, 0.72), (0.42, 0.48), (0.58, 0.48), (0.66, 0.72)]),
                fill=fill, outline=outline, width=w_out,
            )
            d.rounded_rectangle(
                box(0.35, 0.44, 0.65, 0.50), radius=S * 0.025,
                fill=fill, outline=outline, width=w_out,
            )
            d.ellipse(
                box(0.34, 0.17, 0.66, 0.47),
                fill=fill, outline=outline, width=w_out,
            )
            # Điểm nhấn tinh tế
            d.line([pt(0.33, 0.78), pt(0.67, 0.78)], fill=accent, width=w_acc)

        elif piece_type == chess.ROOK:
            # Đế xe
            d.rounded_rectangle(
                box(0.19, 0.78, 0.81, 0.88), radius=S * 0.03,
                fill=fill, outline=outline, width=w_out,
            )
            d.polygon(
                poly([(0.24, 0.78), (0.29, 0.71), (0.71, 0.71), (0.76, 0.78)]),
                fill=fill, outline=outline, width=w_out,
            )
            # Thân tháp
            d.polygon(
                poly([(0.30, 0.71), (0.33, 0.39), (0.67, 0.39), (0.70, 0.71)]),
                fill=fill, outline=outline, width=w_out,
            )
            # Đỉnh thành có 3 lỗ châu mai
            d.polygon(
                poly([
                    (0.22, 0.39), (0.22, 0.18), (0.35, 0.18), (0.35, 0.27),
                    (0.43, 0.27), (0.43, 0.18), (0.57, 0.18), (0.57, 0.27),
                    (0.65, 0.27), (0.65, 0.18), (0.78, 0.18), (0.78, 0.39),
                ]),
                fill=fill, outline=outline, width=w_out,
            )
            d.line([pt(0.31, 0.71), pt(0.69, 0.71)], fill=accent, width=w_acc)
            d.line([pt(0.32, 0.40), pt(0.68, 0.40)], fill=accent, width=w_acc)

        elif piece_type == chess.KNIGHT:
            # Đế mã
            d.rounded_rectangle(
                box(0.19, 0.78, 0.81, 0.88), radius=S * 0.03,
                fill=fill, outline=outline, width=w_out,
            )
            d.rounded_rectangle(
                box(0.24, 0.72, 0.76, 0.79), radius=S * 0.025,
                fill=fill, outline=outline, width=w_out,
            )
            # Đầu & cổ ngựa kinh điển Staunton
            d.polygon(
                poly([
                    (0.28, 0.73), (0.32, 0.58), (0.44, 0.44),
                    (0.36, 0.46), (0.26, 0.50), (0.20, 0.45),
                    (0.20, 0.38), (0.30, 0.26), (0.38, 0.19),
                    (0.40, 0.11), (0.48, 0.17), (0.59, 0.20),
                    (0.70, 0.30), (0.76, 0.45), (0.75, 0.60),
                    (0.71, 0.73),
                ]),
                fill=fill, outline=outline, width=w_out,
            )
            # Mắt, mũi và đường bờm ngựa
            d.ellipse(box(0.34, 0.28, 0.40, 0.34), fill=accent)
            d.ellipse(box(0.23, 0.41, 0.27, 0.45), fill=accent)
            d.line(
                poly([(0.56, 0.25), (0.65, 0.35), (0.69, 0.49), (0.66, 0.66)]),
                fill=accent, width=w_acc,
            )

        elif piece_type == chess.BISHOP:
            # Đế tượng
            d.rounded_rectangle(
                box(0.19, 0.79, 0.81, 0.88), radius=S * 0.03,
                fill=fill, outline=outline, width=w_out,
            )
            d.polygon(
                poly([(0.26, 0.79), (0.32, 0.71), (0.68, 0.71), (0.74, 0.79)]),
                fill=fill, outline=outline, width=w_out,
            )
            d.polygon(
                poly([(0.33, 0.71), (0.40, 0.53), (0.60, 0.53), (0.67, 0.71)]),
                fill=fill, outline=outline, width=w_out,
            )
            # Mũ giám mục (mitre)
            d.ellipse(
                box(0.30, 0.22, 0.70, 0.58),
                fill=fill, outline=outline, width=w_out,
            )
            # Hạt tròn trên đỉnh
            d.ellipse(
                box(0.44, 0.11, 0.56, 0.23),
                fill=fill, outline=outline, width=w_out,
            )
            # Cổ áo & chữ thập đặc trưng của Tượng
            d.line([pt(0.36, 0.56), pt(0.64, 0.56)], fill=accent, width=w_acc)
            d.line([pt(0.50, 0.30), pt(0.50, 0.46)], fill=accent, width=w_acc + 1)
            d.line([pt(0.42, 0.38), pt(0.58, 0.38)], fill=accent, width=w_acc + 1)
            d.line([pt(0.56, 0.26), pt(0.66, 0.38)], fill=outline, width=w_out)

        elif piece_type == chess.QUEEN:
            # Đế hậu
            d.rounded_rectangle(
                box(0.19, 0.79, 0.81, 0.88), radius=S * 0.03,
                fill=fill, outline=outline, width=w_out,
            )
            d.rounded_rectangle(
                box(0.24, 0.72, 0.76, 0.79), radius=S * 0.025,
                fill=fill, outline=outline, width=w_out,
            )
            # Vương miện 5 mũi nhọn
            d.polygon(
                poly([
                    (0.26, 0.73), (0.14, 0.32), (0.31, 0.51),
                    (0.32, 0.22), (0.44, 0.48), (0.50, 0.18),
                    (0.56, 0.48), (0.68, 0.22), (0.69, 0.51),
                    (0.86, 0.32), (0.74, 0.73),
                ]),
                fill=fill, outline=outline, width=w_out,
            )
            # 5 viên ngọc trên đỉnh vương miện
            for cx, cy in (
                (0.14, 0.29),
                (0.32, 0.20),
                (0.50, 0.16),
                (0.68, 0.20),
                (0.86, 0.29),
            ):
                r = 0.048
                d.ellipse(
                    box(cx - r, cy - r, cx + r, cy + r),
                    fill=fill, outline=outline, width=max(2, w_out - 1),
                )
            d.line([pt(0.28, 0.65), pt(0.72, 0.65)], fill=accent, width=w_acc)
            d.line([pt(0.27, 0.72), pt(0.73, 0.72)], fill=accent, width=w_acc)

        elif piece_type == chess.KING:
            # Thập giá trên đỉnh Vua
            d.rectangle(
                box(0.46, 0.09, 0.54, 0.31),
                fill=fill, outline=outline, width=max(2, w_out - 1),
            )
            d.rectangle(
                box(0.39, 0.14, 0.61, 0.22),
                fill=fill, outline=outline, width=max(2, w_out - 1),
            )
            # Thân vương miện Vua
            d.polygon(
                poly([
                    (0.25, 0.73), (0.17, 0.49), (0.21, 0.36),
                    (0.34, 0.32), (0.45, 0.38), (0.50, 0.29),
                    (0.55, 0.38), (0.66, 0.32), (0.79, 0.36),
                    (0.83, 0.49), (0.75, 0.73),
                ]),
                fill=fill, outline=outline, width=w_out,
            )
            # Đế Vua
            d.rounded_rectangle(
                box(0.24, 0.72, 0.76, 0.79), radius=S * 0.025,
                fill=fill, outline=outline, width=w_out,
            )
            d.rounded_rectangle(
                box(0.19, 0.79, 0.81, 0.88), radius=S * 0.03,
                fill=fill, outline=outline, width=w_out,
            )
            # Đường chi tiết chia đôi vương miện
            d.line([pt(0.50, 0.33), pt(0.50, 0.65)], fill=accent, width=w_acc)
            d.line([pt(0.27, 0.65), pt(0.73, 0.65)], fill=accent, width=w_acc)
            d.line([pt(0.26, 0.72), pt(0.74, 0.72)], fill=accent, width=w_acc)

        return img.resize((target_size, target_size), Image.Resampling.LANCZOS)

    def _square_to_xy(
        self, sq: chess.Square, perspective: chess.Color
    ) -> Tuple[int, int]:
        file_idx = chess.square_file(sq)
        rank_idx = chess.square_rank(sq)
        if perspective == chess.WHITE:
            col = file_idx
            row = 7 - rank_idx
        else:
            col = 7 - file_idx
            row = rank_idx
        return self.EVAL_BAR_W + col * self.SQ_SIZE, row * self.SQ_SIZE

    def _draw_eval_bar(
        self,
        draw: ImageDraw.ImageDraw,
        eval_obj: Optional[EngineEval],
        perspective: chess.Color,
    ) -> None:
        win_w = eval_obj.win_percent_white() if eval_obj else 50.0
        # Giới hạn chút để thanh luôn thấy ranh giới trừ khi chiếu hết
        if eval_obj and eval_obj.mate is None:
            win_w = max(4.0, min(96.0, win_w))

        bar_w = self.EVAL_BAR_W
        bar_h = self.IMG_H

        white_color = (242, 242, 242)
        black_color = (42, 40, 38)

        if perspective == chess.WHITE:
            white_h = int(round(bar_h * (win_w / 100.0)))
            black_h = bar_h - white_h
            draw.rectangle([0, 0, bar_w - 1, black_h], fill=black_color)
            draw.rectangle([0, black_h, bar_w - 1, bar_h], fill=white_color)
        else:
            white_h = int(round(bar_h * (win_w / 100.0)))
            draw.rectangle([0, 0, bar_w - 1, white_h], fill=white_color)
            draw.rectangle([0, white_h, bar_w - 1, bar_h], fill=black_color)

        # Vạch chia giữa 50/50
        mid_y = bar_h // 2
        draw.line([(0, mid_y), (bar_w - 1, mid_y)], fill=(130, 130, 130), width=1)
        # Viền phân cách với bàn cờ
        draw.line([(bar_w - 1, 0), (bar_w - 1, bar_h)], fill=(25, 25, 25), width=2)

        # Hiển thị chỉ số Eval gọn đẹp
        if eval_obj is not None:
            if eval_obj.mate is not None:
                txt = f"M{abs(eval_obj.mate)}" if eval_obj.mate != 0 else "#"
            else:
                v = abs((eval_obj.cp or 0) / 100.0)
                txt = f"{v:.1f}" if v < 10 else f"{int(round(v))}"

            white_ahead = win_w >= 50.0
            white_at_bottom = perspective == chess.WHITE
            put_at_bottom = white_ahead == white_at_bottom

            text_color = (30, 30, 30) if white_ahead else (240, 240, 240)
            bbox = draw.textbbox((0, 0), txt, font=self._font_eval)
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
            tx = max(1, (bar_w - tw) // 2)
            ty = (bar_h - th - 6) if put_at_bottom else 5
            draw.text((tx, ty), txt, fill=text_color, font=self._font_eval)

    def _draw_arrow(
        self,
        img: Image.Image,
        from_sq: chess.Square,
        to_sq: chess.Square,
        perspective: chess.Color,
        color: Tuple[int, int, int, int] = (245, 166, 35, 200),
    ) -> None:
        overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(overlay)
        fx, fy = self._square_to_xy(from_sq, perspective)
        tx, ty = self._square_to_xy(to_sq, perspective)
        x1, y1 = fx + self.SQ_SIZE / 2, fy + self.SQ_SIZE / 2
        x2, y2 = tx + self.SQ_SIZE / 2, ty + self.SQ_SIZE / 2

        dx, dy = x2 - x1, y2 - y1
        dist = math.hypot(dx, dy)
        if dist < 1:
            return
        ux, uy = dx / dist, dy / dist

        head_len = self.SQ_SIZE * 0.34
        head_w = self.SQ_SIZE * 0.24
        shaft_end_x = x2 - ux * head_len
        shaft_end_y = y2 - uy * head_len

        d.line([(x1, y1), (shaft_end_x, shaft_end_y)], fill=color, width=11)
        px, py = -uy, ux
        tip = (x2, y2)
        left = (shaft_end_x + px * head_w, shaft_end_y + py * head_w)
        right = (shaft_end_x - px * head_w, shaft_end_y - py * head_w)
        d.polygon([tip, left, right], fill=color)
        img.alpha_composite(overlay)

    def _draw_badge(
        self,
        img: Image.Image,
        sq: chess.Square,
        classification: str,
        perspective: chess.Color,
    ) -> None:
        meta = CLASSIFICATION_META.get(classification)
        if not meta:
            return
        sx, sy = self._square_to_xy(sq, perspective)
        r = 13
        cx = sx + self.SQ_SIZE - r - 2
        cy = sy + r + 2
        d = ImageDraw.Draw(img)
        # Viền trắng + nền màu đặc trưng Chess.com
        d.ellipse(
            [cx - r - 1, cy - r - 1, cx + r + 1, cy + r + 1],
            fill=(255, 255, 255, 240),
        )
        d.ellipse(
            [cx - r, cy - r, cx + r, cy + r],
            fill=meta["badge_bg"] + (255,),
        )
        sym = meta["symbol"]
        # Dùng ký tự ASCII an toàn tuyệt đối cho mọi font Windows/Linux
        ascii_sym = {"★": "*", "✓": "OK", "●": "+"}.get(sym, sym)
        bbox = d.textbbox((0, 0), ascii_sym, font=self._font_badge)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        d.text(
            (cx - tw / 2, cy - th / 2 - 2),
            ascii_sym,
            fill=meta["badge_fg"] + (255,),
            font=self._font_badge,
        )

    def render_png_bytes(
        self,
        board: chess.Board,
        perspective: chess.Color,
        last_move: Optional[chess.Move] = None,
        selected_square: Optional[chess.Square] = None,
        legal_targets: Optional[Set[chess.Square]] = None,
        eval_obj: Optional[EngineEval] = None,
        badge_square: Optional[chess.Square] = None,
        badge_classification: Optional[str] = None,
        hint_move: Optional[chess.Move] = None,
    ) -> io.BytesIO:
        """Render toàn bộ bàn cờ sang PNG trong RAM (io.BytesIO)."""
        img = Image.new("RGBA", (self.IMG_W, self.IMG_H), (30, 30, 30, 255))
        draw = ImageDraw.Draw(img)

        # 1. Thanh đánh giá (Eval Bar) bên trái
        self._draw_eval_bar(draw, eval_obj, perspective)

        # 2. Lưới 8x8 ô cờ
        checked_king_sq = (
            board.king(board.turn) if board.is_check() else None
        )

        for rank in range(8):
            for file in range(8):
                sq = chess.square(file, rank)
                is_light = (file + rank) % 2 == 1
                sx, sy = self._square_to_xy(sq, perspective)

                bg = self.LIGHT_SQ if is_light else self.DARK_SQ
                if last_move and sq in (last_move.from_square, last_move.to_square):
                    bg = self.LAST_LIGHT if is_light else self.LAST_DARK
                if selected_square is not None and sq == selected_square:
                    bg = self.SEL_LIGHT if is_light else self.SEL_DARK
                if checked_king_sq is not None and sq == checked_king_sq:
                    bg = self.CHECK_BG

                draw.rectangle(
                    [sx, sy, sx + self.SQ_SIZE - 1, sy + self.SQ_SIZE - 1],
                    fill=bg,
                )

                # Tọa độ cạnh trái (1-8) và cạnh dưới (a-h)
                coord_color = self.DARK_SQ if is_light else self.LIGHT_SQ
                if last_move and sq in (last_move.from_square, last_move.to_square):
                    coord_color = (90, 95, 30)

                left_file = 0 if perspective == chess.WHITE else 7
                bottom_rank = 0 if perspective == chess.WHITE else 7

                if file == left_file:
                    draw.text(
                        (sx + 3, sy + 2),
                        str(rank + 1),
                        fill=coord_color,
                        font=self._font_coord,
                    )
                if rank == bottom_rank:
                    lbl = chr(ord("a") + file)
                    bbox = draw.textbbox((0, 0), lbl, font=self._font_coord)
                    tw = bbox[2] - bbox[0]
                    th = bbox[3] - bbox[1]
                    draw.text(
                        (sx + self.SQ_SIZE - tw - 4, sy + self.SQ_SIZE - th - 4),
                        lbl,
                        fill=coord_color,
                        font=self._font_coord,
                    )

        # 3. Đánh dấu ô đích hợp lệ khi người chơi đang chọn 1 quân cờ
        if legal_targets:
            dot_overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
            dd = ImageDraw.Draw(dot_overlay)
            for tsq in legal_targets:
                tx, ty = self._square_to_xy(tsq, perspective)
                cx = tx + self.SQ_SIZE // 2
                cy = ty + self.SQ_SIZE // 2
                has_piece = board.piece_at(tsq) is not None
                if has_piece:
                    r = self.SQ_SIZE // 2 - 4
                    dd.ellipse(
                        [cx - r, cy - r, cx + r, cy + r],
                        outline=(0, 0, 0, 75),
                        width=7,
                    )
                else:
                    r = 12
                    dd.ellipse(
                        [cx - r, cy - r, cx + r, cy + r],
                        fill=(0, 0, 0, 68),
                    )
            img.alpha_composite(dot_overlay)

        # 4. Vẽ quân cờ từ sprite cache
        for sq, piece in board.piece_map().items():
            sprite = self._piece_sprites.get((piece.piece_type, piece.color))
            if sprite is not None:
                sx, sy = self._square_to_xy(sq, perspective)
                img.alpha_composite(sprite, (sx, sy))

        # 5. Mũi tên gợi ý (nếu người chơi bấm Gợi ý)
        if hint_move is not None:
            self._draw_arrow(
                img, hint_move.from_square, hint_move.to_square, perspective
            )

        # 6. Huy hiệu đánh giá nước đi kiểu Chess.com
        if badge_square is not None and badge_classification is not None:
            self._draw_badge(img, badge_square, badge_classification, perspective)

        out = io.BytesIO()
        img.convert("RGB").save(out, format="PNG", optimize=True)
        out.seek(0)
        return out


# ==============================================================================
# 5. TRẠNG THÁI VÁN CỜ (PER-GAME LOCK, COOLDOWN EDIT, LỊCH SỬ & THỐNG KÊ)
# ==============================================================================
@dataclass
class ChessGame:
    game_id: str
    user_id: int
    user_name: str
    channel_id: int
    player_color: chess.Color
    difficulty: str
    board: chess.Board = field(default_factory=chess.Board)
    message_id: Optional[int] = None
    thread_id: Optional[int] = None

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_activity: float = field(default_factory=time.monotonic)
    last_edit_ts: float = 0.0

    # Trạng thái UI chọn quân / phân trang (>25 nước của Hậu)
    selected_square: Optional[chess.Square] = None
    dest_page: int = 0
    hint_move: Optional[chess.Move] = None

    # Đánh giá & lịch sử kiểu Chess.com
    cached_eval: EngineEval = field(
        default_factory=lambda: EngineEval(
            cp=25, mate=None, best_move_uci="e2e4", source="opening"
        )
    )
    last_player_review: Optional[MoveReview] = None
    last_bot_san: Optional[str] = None
    last_bot_source: str = "stockfish.online"
    player_reviews: List[MoveReview] = field(default_factory=list)
    san_history: List[str] = field(default_factory=list)
    uci_history: List[str] = field(default_factory=list)
    eval_snapshots: List[EngineEval] = field(default_factory=list)
    finished: bool = False
    view: Optional[discord.ui.View] = None

    def touch(self) -> None:
        self.last_activity = time.monotonic()

    async def wait_edit_cooldown(self) -> None:
        """Giữ khoảng cách tối thiểu giữa các lần edit để tránh Discord 429."""
        elapsed = time.monotonic() - self.last_edit_ts
        if elapsed < MIN_EDIT_INTERVAL:
            await asyncio.sleep(MIN_EDIT_INTERVAL - elapsed)
        self.last_edit_ts = time.monotonic()

    def average_accuracy(self) -> Optional[float]:
        if not self.player_reviews:
            return None
        return sum(r.accuracy for r in self.player_reviews) / len(self.player_reviews)

    def last_move(self) -> Optional[chess.Move]:
        return self.board.peek() if self.board.move_stack else None

    def format_recent_moves(self, max_full_moves: int = 6) -> str:
        if not self.san_history:
            return "_Chưa có nước đi nào._"
        pairs = []
        for i in range(0, len(self.san_history), 2):
            num = i // 2 + 1
            w = self.san_history[i]
            b = self.san_history[i + 1] if i + 1 < len(self.san_history) else ""
            pairs.append(f"`{num}. {w}`" + (f" `{b}`" if b else ""))
        if len(pairs) > max_full_moves:
            return "... " + " ".join(pairs[-max_full_moves:])
        return " ".join(pairs)

    def format_full_pgn(self, limit: int = 850) -> str:
        if not self.san_history:
            return "(Trống)"
        chunks = []
        for i in range(0, len(self.san_history), 2):
            num = i // 2 + 1
            w = self.san_history[i]
            b = self.san_history[i + 1] if i + 1 < len(self.san_history) else ""
            chunks.append(f"{num}. {w}" + (f" {b}" if b else ""))
        pgn = " ".join(chunks)
        if len(pgn) > limit:
            pgn = pgn[: limit - 3] + "..."
        return pgn

    def classification_counts(self) -> Dict[str, int]:
        counts = {k: 0 for k in CLASSIFICATION_META}
        for r in self.player_reviews:
            if r.classification in counts:
                counts[r.classification] += 1
        return counts


def parse_user_move(board: chess.Board, raw_text: str) -> Optional[chess.Move]:
    """Hỗ trợ nhập cả SAN (e4, Nf3, O-O, e8=Q) lẫn UCI (e2e4, e7e8q)."""
    text = (raw_text or "").strip()
    if not text:
        return None
    # Chuẩn hóa ký hiệu nhập thành & gạch nối
    norm = text.replace("0-0-0", "O-O-O").replace("0-0", "O-O")
    norm = norm.replace("o-o-o", "O-O-O").replace("o-o", "O-O")

    # 1. Thử SAN chuẩn
    for candidate in (norm, norm[0].upper() + norm[1:] if len(norm) >= 2 else norm):
        try:
            mv = board.parse_san(candidate)
            if mv in board.legal_moves:
                return mv
        except Exception:
            pass

    # 2. Thử UCI (chấp nhận cả "e2-e4" hay "e2 e4")
    uci_clean = norm.lower().replace("-", "").replace(" ", "")
    if len(uci_clean) in (4, 5):
        try:
            mv = chess.Move.from_uci(uci_clean)
            if mv in board.legal_moves:
                return mv
        except Exception:
            pass
        # Tự động phong Hậu nếu người chơi gõ e7e8 mà quên chữ q
        if len(uci_clean) == 4:
            try:
                mv_q = chess.Move.from_uci(uci_clean + "q")
                if mv_q in board.legal_moves:
                    return mv_q
            except Exception:
                pass

    return None


def describe_game_result(board: chess.Board, player_color: chess.Color) -> Tuple[str, int]:
    """Trả về (tiêu đề kết quả, màu embed)."""
    if board.is_checkmate():
        winner = not board.turn
        if winner == player_color:
            return "🏆 Chiến thắng! Bạn đã chiếu hết Stockfish!", 0x22C55E
        return "🤖 Thất bại! Stockfish đã chiếu hết bạn!", 0xEF4444
    if board.is_stalemate():
        return "🤝 Hòa cờ — Hết nước đi (Stalemate)", 0xF59E0B
    if board.is_insufficient_material():
        return "🤝 Hòa cờ — Không đủ lực lượng chiếu hết", 0xF59E0B
    if board.is_seventyfive_moves() or board.can_claim_fifty_moves():
        return "🤝 Hòa cờ — Luật 50 nước đi", 0xF59E0B
    if board.is_fivefold_repetition() or board.can_claim_threefold_repetition():
        return "🤝 Hòa cờ — Lặp lại thế cờ 3 lần", 0xF59E0B
    return "🤝 Ván cờ kết thúc hòa", 0xF59E0B


# ==============================================================================
# 6. DISCORD UI: MODAL NHẬP NƯỚC & VIEW TƯƠNG TÁC (XỬ LÝ >25 OPTIONS AN TOÀN)
# ==============================================================================
class MoveInputModal(discord.ui.Modal, title="⌨️ Nhập nước đi cờ vua"):
    move_input = discord.ui.TextInput(
        label="Nước đi (SAN hoặc tọa độ UCI)",
        placeholder="VD: e4, Nf3, Qxd5, O-O, e2e4, e7e8q",
        required=True,
        min_length=2,
        max_length=12,
    )

    def __init__(self, cog: "ChessCog", game: ChessGame) -> None:
        super().__init__()
        self.cog = cog
        self.game = game

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.game.user_id:
            await interaction.response.send_message(
                "❌ Đây là ván cờ của người khác!", ephemeral=True
            )
            return
        if self.game.finished:
            await interaction.response.send_message(
                "ℹ️ Ván cờ này đã kết thúc rồi.", ephemeral=True
            )
            return
        if self.game.lock.locked():
            await interaction.response.send_message(
                "⏳ Đang xử lý nước đi trước, vui lòng chờ giây lát!", ephemeral=True
            )
            return

        mv = parse_user_move(self.game.board, self.move_input.value)
        if mv is None:
            await interaction.response.send_message(
                f"❌ Nước đi `{self.move_input.value}` không hợp lệ ở thế cờ hiện tại!\n"
                "Hãy nhập theo chuẩn SAN (`e4`, `Nf3`, `O-O`, `e8=Q`) hoặc tọa độ (`e2e4`, `g1f3`).",
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        await self.cog.process_player_move(self.game, mv, interaction)

    async def on_error(
        self, interaction: discord.Interaction, error: Exception
    ) -> None:
        print(f"❌ [CHESS MODAL ERROR] {type(error).__name__}: {error}", flush=True)
        try:
            msg = f"❌ Đã xảy ra lỗi khi xử lý nước đi: `{type(error).__name__}`"
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception:
            pass


class PieceSelect(discord.ui.Select):
    """Menu 1: Chọn quân cờ muốn di chuyển (tối đa 16 quân -> luôn <= 25 options)."""

    def __init__(self, cog: "ChessCog", game: ChessGame) -> None:
        self.cog = cog
        self.game = game

        # Gom nhóm nước đi hợp lệ theo ô xuất phát
        moves_by_from: Dict[chess.Square, List[chess.Move]] = {}
        for mv in game.board.legal_moves:
            moves_by_from.setdefault(mv.from_square, []).append(mv)

        # Sắp xếp ưu tiên quân mạnh trước (Vua/Hậu/Xe/Tượng/Mã/Tốt) rồi theo tên ô
        order = {
            chess.QUEEN: 0,
            chess.ROOK: 1,
            chess.BISHOP: 2,
            chess.KNIGHT: 3,
            chess.KING: 4,
            chess.PAWN: 5,
        }
        sorted_squares = sorted(
            moves_by_from.keys(),
            key=lambda sq: (
                order.get(game.board.piece_at(sq).piece_type, 9)
                if game.board.piece_at(sq)
                else 9,
                chess.square_name(sq),
            ),
        )

        options: List[discord.SelectOption] = []
        for sq in sorted_squares[:SELECT_MAX_OPTIONS]:
            piece = game.board.piece_at(sq)
            if piece is None:
                continue
            sq_name = chess.square_name(sq)
            cnt = len(moves_by_from[sq])
            options.append(
                discord.SelectOption(
                    label=f"{PIECE_SYMBOL[piece.piece_type]} {PIECE_NAMES_VI[piece.piece_type]} ở {sq_name.upper()} ({cnt} nước)"[:100],
                    value=str(sq),
                    default=(game.selected_square == sq),
                )
            )

        disabled = (
            game.finished
            or game.board.turn != game.player_color
            or not options
        )
        if not options:
            options = [discord.SelectOption(label="Không có nước đi", value="none")]
            disabled = True

        super().__init__(
            placeholder="1️⃣ Chọn quân cờ muốn đi...",
            min_values=1,
            max_values=1,
            options=options,
            disabled=disabled,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.game.user_id:
            await interaction.response.send_message(
                "❌ Chỉ người tạo ván mới được đi quân!", ephemeral=True
            )
            return
        if self.game.finished:
            await interaction.response.send_message(
                "ℹ️ Ván cờ đã kết thúc.", ephemeral=True
            )
            return
        if self.game.lock.locked():
            await interaction.response.send_message(
                "⏳ Đang xử lý nước đi, chờ một chút nhé!", ephemeral=True
            )
            return

        val = self.values[0]
        if val == "none":
            await interaction.response.defer()
            return

        async with self.game.lock:
            self.game.touch()
            self.game.selected_square = int(val)
            self.game.dest_page = 0
            await interaction.response.defer()
            await self.cog.refresh_board_message(self.game, interaction)


class DestinationSelect(discord.ui.Select):
    """
    Menu 2: Chọn ô đích của quân đã chọn.
    Tự động phân trang khi quân cờ (đặc biệt là quân Hậu) có > 25 nước hợp lệ,
    bảo đảm 100% số options gửi lên Discord luôn <= 25.
    """

    PAGE_NEXT_VAL = "__page_next__"
    PAGE_PREV_VAL = "__page_prev__"

    def __init__(self, cog: "ChessCog", game: ChessGame) -> None:
        self.cog = cog
        self.game = game

        options: List[discord.SelectOption] = []
        disabled = True
        placeholder = "2️⃣ Hãy chọn quân cờ ở menu trên trước..."

        if (
            not game.finished
            and game.board.turn == game.player_color
            and game.selected_square is not None
        ):
            legal_for_sq = [
                mv
                for mv in game.board.legal_moves
                if mv.from_square == game.selected_square
            ]
            # Sắp xếp ưu tiên: Chiếu hết / Chiếu / Ăn quân / Phong cấp / Nước thường
            def _move_priority(mv: chess.Move) -> Tuple[int, str]:
                prio = 3
                if game.board.gives_check(mv):
                    prio = 0
                elif game.board.is_capture(mv):
                    prio = 1
                elif mv.promotion:
                    prio = 2
                return (prio, mv.uci())

            legal_for_sq.sort(key=_move_priority)

            total = len(legal_for_sq)
            if total > 0:
                disabled = False
                piece = game.board.piece_at(game.selected_square)
                p_name = PIECE_NAMES_VI.get(piece.piece_type, "Quân") if piece else "Quân"
                sq_lbl = chess.square_name(game.selected_square).upper()

                if total <= SELECT_MAX_OPTIONS:
                    page_moves = legal_for_sq
                    has_prev = False
                    has_next = False
                    placeholder = f"2️⃣ Chọn nước cho {p_name} {sq_lbl} ({total} nước)..."
                else:
                    # Phân trang an toàn (tối đa 23 nước/trang + tối đa 2 nút chuyển trang = <= 25!)
                    per_page = SELECT_MAX_OPTIONS - 2  # 23
                    total_pages = math.ceil(total / per_page)
                    page = max(0, min(game.dest_page, total_pages - 1))
                    game.dest_page = page
                    start = page * per_page
                    page_moves = legal_for_sq[start : start + per_page]
                    has_prev = page > 0
                    has_next = page < total_pages - 1
                    placeholder = (
                        f"2️⃣ {p_name} {sq_lbl} — Trang {page + 1}/{total_pages} ({total} nước)..."
                    )

                if has_prev:
                    options.append(
                        discord.SelectOption(
                            label="⬅️ Trang nước đi trước",
                            value=self.PAGE_PREV_VAL,
                            description="Quay lại danh sách nước đi trước đó",
                        )
                    )

                for mv in page_moves:
                    san = game.board.san(mv)
                    to_sq = chess.square_name(mv.to_square).upper()
                    tags = []
                    if game.board.is_castling(mv):
                        tags.append("Nhập thành")
                    elif game.board.is_capture(mv):
                        cap = game.board.piece_at(mv.to_square)
                        cap_name = PIECE_NAMES_VI.get(cap.piece_type, "quân") if cap else "Tốt (bắt qua đường)"
                        tags.append(f"Ăn {cap_name}")
                    if mv.promotion:
                        tags.append(f"Phong {PIECE_NAMES_VI.get(mv.promotion, 'Hậu')}")
                    if game.board.gives_check(mv):
                        tags.append("Chiếu!")
                    desc = " • ".join(tags) if tags else f"Đi tới ô {to_sq}"
                    options.append(
                        discord.SelectOption(
                            label=f"{san}  ({chess.square_name(mv.from_square)} → {chess.square_name(mv.to_square)})"[:100],
                            value=mv.uci(),
                            description=desc[:100],
                        )
                    )

                if has_next:
                    options.append(
                        discord.SelectOption(
                            label="➡️ Xem thêm nước đi (Trang tiếp)",
                            value=self.PAGE_NEXT_VAL,
                            description="Quân này có >25 nước hợp lệ",
                        )
                    )

                # Chốt bảo vệ tuyệt đối không bao giờ vượt 25 options
                options = options[:SELECT_MAX_OPTIONS]

        if not options:
            options = [discord.SelectOption(label="Chưa chọn quân", value="none")]
            disabled = True

        super().__init__(
            placeholder=placeholder[:150],
            min_values=1,
            max_values=1,
            options=options,
            disabled=disabled,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.game.user_id:
            await interaction.response.send_message(
                "❌ Chỉ người tạo ván mới được đi quân!", ephemeral=True
            )
            return
        if self.game.finished:
            await interaction.response.send_message(
                "ℹ️ Ván cờ đã kết thúc.", ephemeral=True
            )
            return
        if self.game.lock.locked():
            await interaction.response.send_message(
                "⏳ Đang xử lý nước đi trước, chờ một chút nhé!", ephemeral=True
            )
            return

        val = self.values[0]
        if val == "none":
            await interaction.response.defer()
            return

        if val in (self.PAGE_NEXT_VAL, self.PAGE_PREV_VAL):
            async with self.game.lock:
                self.game.touch()
                self.game.dest_page += 1 if val == self.PAGE_NEXT_VAL else -1
                await interaction.response.defer()
                await self.cog.refresh_board_message(self.game, interaction)
            return

        try:
            mv = chess.Move.from_uci(val)
        except ValueError:
            await interaction.response.send_message("❌ Nước đi lỗi!", ephemeral=True)
            return

        if mv not in self.game.board.legal_moves:
            await interaction.response.send_message(
                "❌ Nước đi không còn hợp lệ!", ephemeral=True
            )
            return

        await interaction.response.defer()
        await self.cog.process_player_move(self.game, mv, interaction)


class ChessGameView(discord.ui.View):
    """View tương tác chính gắn dưới bàn cờ (mượt trên cả PC lẫn Mobile)."""

    def __init__(self, cog: "ChessCog", game: ChessGame) -> None:
        super().__init__(timeout=GAME_IDLE_TIMEOUT + 60)
        self.cog = cog
        self.game = game
        self._rebuild_items()

    def _rebuild_items(self) -> None:
        self.clear_items()
        self.add_item(PieceSelect(self.cog, self.game))
        self.add_item(DestinationSelect(self.cog, self.game))

        is_my_turn = (not self.game.finished) and (
            self.game.board.turn == self.game.player_color
        )

        btn_modal = discord.ui.Button(
            label="Nhập nước",
            emoji="⌨️",
            style=discord.ButtonStyle.primary,
            disabled=not is_my_turn,
            row=2,
        )
        btn_modal.callback = self._on_modal_btn
        self.add_item(btn_modal)

        btn_hint = discord.ui.Button(
            label="Gợi ý",
            emoji="💡",
            style=discord.ButtonStyle.secondary,
            disabled=not is_my_turn,
            row=2,
        )
        btn_hint.callback = self._on_hint_btn
        self.add_item(btn_hint)

        # Chỉ cho phép Đi lại khi đã đi ít nhất 1 nước của người chơi
        can_undo = is_my_turn and len(self.game.player_reviews) > 0
        btn_undo = discord.ui.Button(
            label="Đi lại",
            emoji="↩️",
            style=discord.ButtonStyle.secondary,
            disabled=not can_undo,
            row=2,
        )
        btn_undo.callback = self._on_undo_btn
        self.add_item(btn_undo)

        btn_resign = discord.ui.Button(
            label="Đầu hàng",
            emoji="🏳️",
            style=discord.ButtonStyle.danger,
            disabled=self.game.finished,
            row=2,
        )
        btn_resign.callback = self._on_resign_btn
        self.add_item(btn_resign)

    async def _check_owner(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.game.user_id:
            await interaction.response.send_message(
                "❌ Đây là ván cờ của người khác! Hãy dùng `/chess` để mở ván riêng nhé.",
                ephemeral=True,
            )
            return False
        if self.game.finished:
            await interaction.response.send_message(
                "ℹ️ Ván cờ này đã kết thúc rồi.", ephemeral=True
            )
            return False
        if self.game.lock.locked():
            await interaction.response.send_message(
                "⏳ Đang xử lý nước đi trước, vui lòng đợi chút nhé!", ephemeral=True
            )
            return False
        return True

    async def _on_modal_btn(self, interaction: discord.Interaction) -> None:
        if not await self._check_owner(interaction):
            return
        await interaction.response.send_modal(MoveInputModal(self.cog, self.game))

    async def _on_hint_btn(self, interaction: discord.Interaction) -> None:
        if not await self._check_owner(interaction):
            return
        await interaction.response.defer()
        await self.cog.show_hint(self.game, interaction)

    async def _on_undo_btn(self, interaction: discord.Interaction) -> None:
        if not await self._check_owner(interaction):
            return
        await interaction.response.defer()
        await self.cog.undo_last_turn(self.game, interaction)

    async def _on_resign_btn(self, interaction: discord.Interaction) -> None:
        if not await self._check_owner(interaction):
            return
        await interaction.response.defer()
        await self.cog.resign_game(self.game, interaction)

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        print(f"❌ [CHESS VIEW ERROR] {type(error).__name__}: {error}", flush=True)
        try:
            msg = f"❌ Lỗi tương tác bàn cờ: `{type(error).__name__}`"
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception:
            pass


# ==============================================================================
# 7. COG CHÍNH: CHESSCOG (SLASHS, CHỐT CHẶN CHATBOT, CLEANUP 15 PHÚT)
# ==============================================================================
class ChessCog(commands.Cog, name="ChessCog"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.renderer = PillowBoardRenderer()
        self.engine = StockfishService()

        # Theo dõi ván đang hoạt động
        self.games: Dict[str, ChessGame] = {}
        self.user_games: Dict[int, str] = {}

        # Danh sách chốt chặn cho chatbot Reimu (O(1) lookup)
        self.active_board_message_ids: Set[int] = set()
        self.active_thread_ids: Set[int] = set()

    async def cog_load(self) -> None:
        if not self.cleanup_stale_games.is_running():
            self.cleanup_stale_games.start()

    async def cog_unload(self) -> None:
        if self.cleanup_stale_games.is_running():
            self.cleanup_stale_games.cancel()
        for game in list(self.games.values()):
            if game.view is not None:
                game.view.stop()
        self.games.clear()
        self.user_games.clear()
        self.active_board_message_ids.clear()
        self.active_thread_ids.clear()
        await self.engine.close()

    # ---------- CHỐT CHẶN BẢO VỆ CHATBOT (RÀNG BUỘC #2) ----------
    def should_ignore_message(self, message: discord.Message) -> bool:
        """
        Trả về True nếu tin nhắn nằm trong thread cờ đang hoạt động HOẶC
        là reply vào một tin nhắn bàn cờ đang hoạt động (kể cả khi có tag/mention bot).
        """
        if message.channel.id in self.active_thread_ids:
            return True
        ref = message.reference
        if ref is not None and ref.message_id in self.active_board_message_ids:
            return True
        return False

    # ---------- QUẢN LÝ VÒNG ĐỜI VÁN CỜ & DỌN RAM ----------
    def _register_game(self, game: ChessGame) -> None:
        self.games[game.game_id] = game
        self.user_games[game.user_id] = game.game_id
        if game.message_id is not None:
            self.active_board_message_ids.add(game.message_id)
        if game.thread_id is not None:
            self.active_thread_ids.add(game.thread_id)

    def _unregister_game(self, game: ChessGame) -> None:
        game.finished = True
        if game.view is not None:
            game.view.stop()
            game.view = None
        if game.message_id is not None:
            self.active_board_message_ids.discard(game.message_id)
        if game.thread_id is not None:
            self.active_thread_ids.discard(game.thread_id)
        self.games.pop(game.game_id, None)
        if self.user_games.get(game.user_id) == game.game_id:
            self.user_games.pop(game.user_id, None)

    @tasks.loop(minutes=1)
    async def cleanup_stale_games(self) -> None:
        """Tự động dọn RAM và gỡ ID khỏi danh sách chặn với ván bỏ dở > 15 phút."""
        now = time.monotonic()
        stale = [
            g for g in list(self.games.values())
            if (now - g.last_activity) > GAME_IDLE_TIMEOUT
        ]
        for game in stale:
            msg_id = game.message_id
            ch_id = game.thread_id or game.channel_id
            self._unregister_game(game)
            if msg_id is not None:
                try:
                    channel = self.bot.get_channel(ch_id)
                    if channel is None:
                        channel = await self.bot.fetch_channel(ch_id)
                    if hasattr(channel, "get_partial_message"):
                        pmsg = channel.get_partial_message(msg_id)
                        embed = self._build_abandoned_embed(game)
                        await pmsg.edit(
                            embed=embed,
                            view=None,
                            allowed_mentions=SAFE_MENTIONS,
                        )
                except Exception:
                    pass

        # Tiện thể đóng Stockfish local nếu đang rảnh lâu
        await self.engine.cleanup_idle_local_engine()

    @cleanup_stale_games.before_loop
    async def _before_cleanup(self) -> None:
        await self.bot.wait_until_ready()

    # ---------- DỰNG EMBED & ẢNH BÀN CỜ ----------
    def _render_game_file(self, game: ChessGame) -> discord.File:
        legal_targets: Optional[Set[chess.Square]] = None
        if (
            not game.finished
            and game.selected_square is not None
            and game.board.turn == game.player_color
        ):
            legal_targets = {
                mv.to_square
                for mv in game.board.legal_moves
                if mv.from_square == game.selected_square
            }

        badge_sq = None
        badge_cls = None
        # Gắn huy hiệu đánh giá lên nước vừa đi của người chơi nếu còn hiện diện trên bàn
        if game.last_player_review is not None:
            try:
                pmv = chess.Move.from_uci(game.last_player_review.uci)
                badge_sq = pmv.to_square
                badge_cls = game.last_player_review.classification
            except Exception:
                pass

        buf = self.renderer.render_png_bytes(
            board=game.board,
            perspective=game.player_color,
            last_move=game.last_move(),
            selected_square=game.selected_square,
            legal_targets=legal_targets,
            eval_obj=game.cached_eval,
            badge_square=badge_sq,
            badge_classification=badge_cls,
            hint_move=game.hint_move,
        )
        return discord.File(buf, filename="board.png")

    def _build_active_embed(self, game: ChessGame, status_note: Optional[str] = None) -> discord.Embed:
        diff_lbl = DIFFICULTY_CONFIG.get(game.difficulty, {}).get("label", game.difficulty)
        color_lbl = "Trắng ⬜" if game.player_color == chess.WHITE else "Đen ⬛"
        turn_is_player = game.board.turn == game.player_color

        lines: List[str] = []
        if status_note:
            lines.append(status_note)

        # Đánh giá nước đi kiểu Chess.com
        if game.last_player_review is not None:
            rev = game.last_player_review
            meta = CLASSIFICATION_META[rev.classification]
            review_line = (
                f"{meta['emoji']} **Nước của bạn:** `{rev.san}` — **{meta['name']} ({meta['symbol']})** "
                f"• Chính xác `{rev.accuracy:.0f}%`"
            )
            if rev.best_san and rev.classification in ("inaccuracy", "mistake", "blunder"):
                review_line += f"\n> 💡 *Nước tốt hơn:* `{rev.best_san}`"
            lines.append(review_line)

        if game.last_bot_san:
            lines.append(
                f"🤖 **Stockfish đáp:** `{game.last_bot_san}` • Thế cờ: `{game.cached_eval.format_score()}`"
            )
        else:
            lines.append(f"📊 **Đánh giá thế cờ:** `{game.cached_eval.format_score()}`")

        if game.board.is_check():
            lines.append("⚠️ **CHIẾU TƯỚNG!** Hãy cứu Vua của bạn!")

        if turn_is_player:
            lines.append(f"🟢 **Lượt của {game.user_name}** ({color_lbl})")
        else:
            lines.append("⏳ **Stockfish đang suy nghĩ...**")

        embed = discord.Embed(
            title=f"♟️ Cờ Vua vs Stockfish • {diff_lbl}",
            description="\n".join(lines),
            color=0x3B82F6 if turn_is_player else 0x64748B,
        )
        embed.add_field(
            name="📜 Lịch sử gần đây",
            value=game.format_recent_moves(6),
            inline=False,
        )
        embed.set_image(url="attachment://board.png")

        avg_acc = game.average_accuracy()
        acc_str = f"Độ chính xác TB: {avg_acc:.1f}% • " if avg_acc is not None else ""
        embed.set_footer(
            text=f"{acc_str}Engine: {game.last_bot_source} • Tự đóng sau 15 phút bỏ dở"
        )
        return embed

    def _build_finished_embed(
        self, game: ChessGame, result_title: str, embed_color: int
    ) -> discord.Embed:
        diff_lbl = DIFFICULTY_CONFIG.get(game.difficulty, {}).get("label", game.difficulty)
        avg_acc = game.average_accuracy()
        acc_display = f"`{avg_acc:.1f}%`" if avg_acc is not None else "`N/A`"
        counts = game.classification_counts()

        summary_lines = [
            f"**{result_title}**",
            f"👤 Người chơi: **{game.user_name}** ({'Trắng' if game.player_color == chess.WHITE else 'Đen'}) • Cấp độ: **{diff_lbl}**",
            f"🎯 Độ chính xác tổng trận: {acc_display} (sau {len(game.player_reviews)} nước)",
        ]
        if game.last_player_review is not None:
            rev = game.last_player_review
            meta = CLASSIFICATION_META[rev.classification]
            summary_lines.append(
                f"{meta['emoji']} Nước cuối của bạn: `{rev.san}` — **{meta['name']} ({meta['symbol']})**"
            )

        embed = discord.Embed(
            title="🏁 Tổng Kết & Đánh Giá Ván Cờ (Chess.com Style)",
            description="\n".join(summary_lines),
            color=embed_color,
        )

        # Bảng thống kê phân loại nước đi
        row1 = (
            f"💎 Thiên tài `!!`: **{counts['brilliant']}**  |  "
            f"🔷 Tuyệt vời `!`: **{counts['great']}**  |  "
            f"⭐ Tốt nhất: **{counts['best']}**"
        )
        row2 = (
            f"✅ Xuất sắc: **{counts['excellent']}**  |  "
            f"👍 Tốt: **{counts['good']}**  |  "
            f"📖 Khai cuộc: **{counts['book']}**"
        )
        row3 = (
            f"⚠️ Không chính xác `?!`: **{counts['inaccuracy']}**  |  "
            f"❌ Sai lầm `?`: **{counts['mistake']}**  |  "
            f"💀 Ngớ ngẩn `??`: **{counts['blunder']}**"
        )
        embed.add_field(
            name="📊 Phân tích nước đi của bạn",
            value=f"{row1}\n{row2}\n{row3}",
            inline=False,
        )
        embed.add_field(
            name="📜 Biên bản (PGN)",
            value=f"```text\n{game.format_full_pgn()}\n```",
            inline=False,
        )
        embed.set_image(url="attachment://board.png")
        embed.set_footer(text="Dùng /chess để bắt đầu ván mới!")
        return embed

    def _build_abandoned_embed(self, game: ChessGame) -> discord.Embed:
        avg_acc = game.average_accuracy()
        acc_str = f"{avg_acc:.1f}%" if avg_acc is not None else "N/A"
        embed = discord.Embed(
            title="⏱️ Ván cờ đã tự động đóng",
            description=(
                f"Ván cờ của **{game.user_name}** không có nước đi mới quá 15 phút "
                f"nên đã được tự động dọn khỏi bộ nhớ.\n"
                f"Số nước đã đi: `{len(game.player_reviews)}` • Độ chính xác TB: `{acc_str}`"
            ),
            color=0x94A3B8,
        )
        embed.set_footer(text="Dùng /chess để mở ván mới bất cứ lúc nào!")
        return embed

    async def _edit_board_message(
        self,
        game: ChessGame,
        embed: discord.Embed,
        file: Optional[discord.File],
        view: Optional[discord.ui.View],
        interaction: Optional[discord.Interaction] = None,
    ) -> None:
        """Edit tin nhắn bàn cờ có áp dụng cooldown chống Rate Limit 429."""
        await game.wait_edit_cooldown()
        kwargs = {
            "embed": embed,
            "view": view,
            "allowed_mentions": SAFE_MENTIONS,
        }
        if file is not None:
            kwargs["attachments"] = [file]

        try:
            if interaction is not None and interaction.message is not None:
                await interaction.edit_original_response(**kwargs)
                return
        except discord.HTTPException as e:
            if e.status == 429:
                retry = getattr(e, "retry_after", 2.0) or 2.0
                await asyncio.sleep(min(float(retry), 5.0))
        except Exception:
            pass

        # Fallback: edit trực tiếp theo channel_id + message_id (dùng cho Modal submit hoặc lúc token đổi)
        if game.message_id is None:
            return
        ch_id = game.thread_id or game.channel_id
        try:
            channel = self.bot.get_channel(ch_id) or await self.bot.fetch_channel(ch_id)
            if hasattr(channel, "get_partial_message"):
                pmsg = channel.get_partial_message(game.message_id)
                await pmsg.edit(**kwargs)
        except discord.HTTPException as e:
            print(f"⚠️ [CHESS HTTP {e.status}] Không thể edit bàn cờ: {e}", flush=True)
        except Exception as e:
            print(f"⚠️ [CHESS] Lỗi edit bàn cờ: {e}", flush=True)

    # ---------- LOGIC XỬ LÝ TƯƠNG TÁC ----------
    async def refresh_board_message(
        self,
        game: ChessGame,
        interaction: Optional[discord.Interaction] = None,
        status_note: Optional[str] = None,
    ) -> None:
        view = ChessGameView(self, game)
        game.view = view
        embed = self._build_active_embed(game, status_note=status_note)
        file = self._render_game_file(game)
        await self._edit_board_message(game, embed, file, view, interaction)

    async def process_player_move(
        self,
        game: ChessGame,
        move: chess.Move,
        interaction: discord.Interaction,
    ) -> None:
        async with game.lock:
            if game.finished or game.board.turn != game.player_color:
                return
            if move not in game.board.legal_moves:
                return

            game.touch()
            game.selected_square = None
            game.dest_page = 0
            game.hint_move = None

            # Lưu snapshot trước khi người chơi đi để hỗ trợ nút "Đi lại"
            board_before = game.board.copy(stack=False)
            eval_before = game.cached_eval
            game.eval_snapshots.append(eval_before)

            san = game.board.san(move)
            game.board.push(move)
            game.san_history.append(san)
            game.uci_history.append(move.uci())

            # 1. Đánh giá nước đi của người chơi bằng Stockfish
            eval_after_player = await self.engine.evaluate(game.board, depth=EVAL_DEPTH)
            review = classify_player_move(
                board_before=board_before,
                move=move,
                san=san,
                player_color=game.player_color,
                eval_before=eval_before,
                eval_after=eval_after_player,
                move_history_uci=game.uci_history,
            )
            game.last_player_review = review
            game.player_reviews.append(review)
            game.cached_eval = eval_after_player
            game.last_bot_source = eval_after_player.source

            # Kiểm tra kết thúc ván ngay sau nước đi của người chơi
            if game.board.is_game_over(claim_draw=True):
                result_title, embed_color = describe_game_result(
                    game.board, game.player_color
                )
                self._unregister_game(game)
                embed = self._build_finished_embed(game, result_title, embed_color)
                file = self._render_game_file(game)
                await self._edit_board_message(game, embed, file, None, interaction)
                return

            # 2. Stockfish chọn nước đáp trả
            bot_move, bot_src = await self.engine.choose_bot_move(
                game.board,
                game.difficulty,
                precomputed_eval=eval_after_player,
            )
            if bot_move is not None and bot_move in game.board.legal_moves:
                bot_san = game.board.san(bot_move)
                game.board.push(bot_move)
                game.san_history.append(bot_san)
                game.uci_history.append(bot_move.uci())
                game.last_bot_san = bot_san
                game.last_bot_source = bot_src

            # Kiểm tra kết thúc ván sau nước đi của Stockfish
            if game.board.is_game_over(claim_draw=True):
                game.cached_eval = await self.engine.evaluate(game.board, depth=EVAL_DEPTH)
                result_title, embed_color = describe_game_result(
                    game.board, game.player_color
                )
                self._unregister_game(game)
                embed = self._build_finished_embed(game, result_title, embed_color)
                file = self._render_game_file(game)
                await self._edit_board_message(game, embed, file, None, interaction)
                return

            # 3. Cập nhật đánh giá & bestmove gợi ý sẵn cho lượt tiếp theo của người chơi
            game.cached_eval = await self.engine.evaluate(game.board, depth=EVAL_DEPTH)
            await self.refresh_board_message(game, interaction)

    async def show_hint(
        self, game: ChessGame, interaction: discord.Interaction
    ) -> None:
        async with game.lock:
            if game.finished or game.board.turn != game.player_color:
                return
            game.touch()
            best_uci = game.cached_eval.best_move_uci
            hint_mv: Optional[chess.Move] = None
            if best_uci:
                try:
                    mv = chess.Move.from_uci(best_uci)
                    if mv in game.board.legal_moves:
                        hint_mv = mv
                except Exception:
                    hint_mv = None
            if hint_mv is None:
                ev = await self.engine.evaluate(game.board, depth=EVAL_DEPTH)
                game.cached_eval = ev
                if ev.best_move_uci:
                    try:
                        mv = chess.Move.from_uci(ev.best_move_uci)
                        if mv in game.board.legal_moves:
                            hint_mv = mv
                    except Exception:
                        hint_mv = None

            if hint_mv is not None:
                game.hint_move = hint_mv
                hint_san = game.board.san(hint_mv)
                note = f"💡 **Gợi ý Stockfish:** `{hint_san}` (`{chess.square_name(hint_mv.from_square)} → {chess.square_name(hint_mv.to_square)}`)"
            else:
                note = "💡 Không tìm thấy gợi ý cho thế cờ này."

            await self.refresh_board_message(game, interaction, status_note=note)

    async def undo_last_turn(
        self, game: ChessGame, interaction: discord.Interaction
    ) -> None:
        async with game.lock:
            if game.finished or not game.player_reviews:
                return
            game.touch()
            game.selected_square = None
            game.dest_page = 0
            game.hint_move = None

            # Lùi lại nước của Stockfish (nếu lượt hiện tại là người chơi) + nước của người chơi
            pops = 2 if (game.board.turn == game.player_color and len(game.board.move_stack) >= 2) else 1
            for _ in range(pops):
                if game.board.move_stack:
                    game.board.pop()
                if game.san_history:
                    game.san_history.pop()
                if game.uci_history:
                    game.uci_history.pop()

            if game.player_reviews:
                game.player_reviews.pop()
            game.last_player_review = game.player_reviews[-1] if game.player_reviews else None
            game.last_bot_san = None
            if game.eval_snapshots:
                game.cached_eval = game.eval_snapshots.pop()
            else:
                game.cached_eval = await self.engine.evaluate(game.board, depth=EVAL_DEPTH)

            await self.refresh_board_message(
                game, interaction, status_note="↩️ **Đã lùi lại 1 lượt đi!**"
            )

    async def resign_game(
        self, game: ChessGame, interaction: discord.Interaction
    ) -> None:
        async with game.lock:
            if game.finished:
                return
            self._unregister_game(game)
            embed = self._build_finished_embed(
                game,
                result_title="🏳️ Bạn đã đầu hàng — Stockfish thắng!",
                embed_color=0xEF4444,
            )
            file = self._render_game_file(game)
            await self._edit_board_message(game, embed, file, None, interaction)

    # ---------- SLASH COMMANDS ----------
    @app_commands.command(
        name="chess",
        description="Chơi cờ vua với Stockfish kèm đánh giá nước đi kiểu Chess.com",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        do_kho="Cấp độ sức mạnh của Stockfish",
        phe="Chọn quân Trắng (đi trước), Đen (đi sau) hoặc Ngẫu nhiên",
        tao_thread="Tạo một Thread riêng cho ván cờ để không làm trôi kênh chat",
    )
    @app_commands.choices(
        do_kho=[
            app_commands.Choice(name="Dễ (~800 ELO)", value="easy"),
            app_commands.Choice(name="Trung bình (~1300 ELO)", value="medium"),
            app_commands.Choice(name="Khó (~1800 ELO)", value="hard"),
            app_commands.Choice(name="Cao thủ (~2400+ ELO)", value="master"),
        ],
        phe=[
            app_commands.Choice(name="Trắng (đi trước)", value="white"),
            app_commands.Choice(name="Đen (đi sau)", value="black"),
            app_commands.Choice(name="Ngẫu nhiên", value="random"),
        ],
    )
    async def slash_chess(
        self,
        interaction: discord.Interaction,
        do_kho: app_commands.Choice[str] = None,
        phe: app_commands.Choice[str] = None,
        tao_thread: bool = False,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "♟️ Lệnh `/chess` chỉ dùng trong server thôi nhé!", ephemeral=True
            )
            return

        # Kiểm tra người dùng đã có ván đang chạy chưa
        existing_id = self.user_games.get(interaction.user.id)
        if existing_id and existing_id in self.games:
            old = self.games[existing_id]
            jump = (
                f"https://discord.com/channels/{interaction.guild_id}/"
                f"{old.thread_id or old.channel_id}/{old.message_id}"
                if old.message_id
                else ""
            )
            msg = "♟️ Bạn đang có một ván cờ chưa kết thúc!"
            if jump:
                msg += f" Nhấn vào [bàn cờ hiện tại]({jump}) để chơi tiếp, hoặc dùng `/chess_end` để hủy ván cũ."
            else:
                msg += " Dùng `/chess_end` để hủy ván cũ trước khi mở ván mới."
            await interaction.response.send_message(msg, ephemeral=True)
            return

        if len(self.games) >= MAX_CONCURRENT_GAMES:
            await interaction.response.send_message(
                "⚠️ Hiện đang có quá nhiều ván cờ chạy song song, hãy thử lại sau ít phút nhé!",
                ephemeral=True,
            )
            return

        await interaction.response.defer()

        diff_val = do_kho.value if do_kho else "medium"
        side_val = phe.value if phe else "white"
        if side_val == "random":
            player_color = random.choice([chess.WHITE, chess.BLACK])
        else:
            player_color = chess.WHITE if side_val == "white" else chess.BLACK

        game_id = f"{interaction.user.id}_{int(time.time() * 1000)}"
        game = ChessGame(
            game_id=game_id,
            user_id=interaction.user.id,
            user_name=interaction.user.display_name,
            channel_id=interaction.channel_id,
            player_color=player_color,
            difficulty=diff_val,
        )

        # Nếu người chơi cầm Đen -> Stockfish đi nước đầu tiên trước
        if player_color == chess.BLACK:
            bot_move, bot_src = await self.engine.choose_bot_move(game.board, diff_val)
            if bot_move is not None and bot_move in game.board.legal_moves:
                bot_san = game.board.san(bot_move)
                game.board.push(bot_move)
                game.san_history.append(bot_san)
                game.uci_history.append(bot_move.uci())
                game.last_bot_san = bot_san
                game.last_bot_source = bot_src
            game.cached_eval = await self.engine.evaluate(game.board, depth=EVAL_DEPTH)

        view = ChessGameView(self, game)
        game.view = view
        embed = self._build_active_embed(game)
        file = self._render_game_file(game)

        # Nếu người dùng chọn tạo Thread riêng cho ván cờ
        if tao_thread and isinstance(interaction.channel, discord.TextChannel):
            try:
                thread = await interaction.channel.create_thread(
                    name=f"♟️ Cờ vua — {interaction.user.display_name}"[:95],
                    type=discord.ChannelType.public_thread,
                    auto_archive_duration=60,
                )
                game.thread_id = thread.id
                self.active_thread_ids.add(thread.id)
                sent_msg = await thread.send(
                    embed=embed,
                    file=file,
                    view=view,
                    allowed_mentions=SAFE_MENTIONS,
                )
                game.message_id = sent_msg.id
                game.last_edit_ts = time.monotonic()
                self._register_game(game)
                await interaction.followup.send(
                    f"♟️ Đã mở bàn cờ riêng tại {thread.mention}!",
                    allowed_mentions=SAFE_MENTIONS,
                )
                return
            except discord.HTTPException as e:
                print(
                    f"⚠️ [CHESS THREAD FALLBACK] HTTP {e.status}: {e}",
                    flush=True,
                )
                # Không đủ quyền tạo/gửi trong thread -> tự động rơi về gửi trực tiếp tại kênh
                if game.thread_id is not None:
                    self.active_thread_ids.discard(game.thread_id)
                    game.thread_id = None
                file = self._render_game_file(game)

        sent_msg = await interaction.followup.send(
            embed=embed,
            file=file,
            view=view,
            wait=True,
            allowed_mentions=SAFE_MENTIONS,
        )
        game.message_id = sent_msg.id
        game.last_edit_ts = time.monotonic()
        self._register_game(game)

    @app_commands.command(
        name="chess_end",
        description="Hủy nhanh ván cờ vua đang dang dở của bạn",
    )
    @app_commands.guild_only()
    async def slash_chess_end(self, interaction: discord.Interaction) -> None:
        existing_id = self.user_games.get(interaction.user.id)
        if not existing_id or existing_id not in self.games:
            await interaction.response.send_message(
                "ℹ️ Bạn không có ván cờ nào đang mở.", ephemeral=True
            )
            return

        game = self.games[existing_id]
        msg_id = game.message_id
        ch_id = game.thread_id or game.channel_id
        self._unregister_game(game)
        if msg_id is not None:
            try:
                ch = self.bot.get_channel(ch_id) or await self.bot.fetch_channel(ch_id)
                if hasattr(ch, "get_partial_message"):
                    await ch.get_partial_message(msg_id).edit(
                        embed=self._build_finished_embed(
                            game,
                            result_title="🏳️ Ván cờ đã được hủy bằng /chess_end",
                            embed_color=0x94A3B8,
                        ),
                        view=None,
                        allowed_mentions=SAFE_MENTIONS,
                    )
            except Exception:
                pass
        await interaction.response.send_message(
            "🏳️ Đã đóng ván cờ đang dang dở của bạn và giải phóng bộ nhớ.",
            ephemeral=True,
        )

    async def cog_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        orig = getattr(error, "original", error)
        print(
            f"❌ [CHESS SLASH ERROR] {type(orig).__name__}: {orig}",
            flush=True,
        )
        try:
            msg = (
                f"❌ Không thể thực hiện lệnh cờ vua (`{type(orig).__name__}`). "
                "Kiểm tra quyền gửi tin nhắn / đính kèm ảnh của bot trong kênh nhé!"
            )
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception:
            pass


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ChessCog(bot))
