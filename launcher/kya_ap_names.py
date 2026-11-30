"""Name resolution for Archipelago PrintJSON overlay/feed text (multi-game aware).

Why the popups showed "X sent Item 234782000 (Location 51000217)":
Item and location IDs in a PrintJSON packet are only meaningful inside the game of
the slot named by each part's "player" field.  The launcher only knows Kya's own
ID tables, so any ID from another game (including the *location* of an item a
friend sends you) fell through to the raw-ID fallback.  The fix is to build name
tables for every game in the multiworld from the server's DataPackage and resolve
each part against the correct slot's game.

Usage inside the launcher's AP websocket loop:

    names = ApNameResolver(local_slot=my_slot, kya_item_ids=ITEM_NAME_TO_ID,
                           kya_location_ids=LOCATION_NAME_TO_ID, kya_game="Kya: Dark Lineage")
    # on cmd == "Connected":     request = names.on_connected(packet)   -> send if not None
    # on cmd == "RoomUpdate":    names.on_room_update(packet)
    # on cmd == "DataPackage":   names.on_data_package(packet)
    # on cmd == "PrintJSON":     text = names.format_overlay(packet)    -> None means "don't show"
"""
from __future__ import annotations

from typing import Any, Optional


class ApNameResolver:
    def __init__(self, local_slot: Optional[int] = None, kya_item_ids: Optional[dict] = None,
                 kya_location_ids: Optional[dict] = None, kya_game: str = "Kya: Dark Lineage"):
        self.local_slot = local_slot
        self.slot_names: dict[int, str] = {}
        self.slot_game: dict[int, str] = {}
        self.item_names: dict[str, dict[int, str]] = {}      # game -> id -> name
        self.location_names: dict[str, dict[int, str]] = {}  # game -> id -> name
        self._requested: set[str] = set()
        # Seed Kya from the launcher's bundled tables so Kya names work before the DataPackage arrives.
        if kya_item_ids:
            self.item_names[kya_game] = {v: k for k, v in kya_item_ids.items()}
        if kya_location_ids:
            self.location_names[kya_game] = {v: k for k, v in kya_location_ids.items()}
        self.kya_game = kya_game
        # Optional display transform for Kya location names (launcher passes _ap_public_location_name).
        self.kya_location_display = None

    # ---- connection / data package plumbing -------------------------------------------------
    def on_connected(self, packet: dict) -> Optional[dict]:
        """Call on 'Connected'. Returns a GetDataPackage request to send (or None)."""
        self.local_slot = packet.get("slot", self.local_slot)
        self._ingest_players(packet.get("players", []))
        for slot, info in (packet.get("slot_info") or {}).items():
            self.slot_game[int(slot)] = info.get("game", "")
        return self._data_package_request()

    def on_room_update(self, packet: dict) -> None:
        if "players" in packet:
            self._ingest_players(packet["players"])

    def _ingest_players(self, players: list) -> None:
        for p in players:
            slot = p.get("slot")
            if slot is not None:
                # alias is what the AP feed shows; fall back to the slot name
                self.slot_names[int(slot)] = p.get("alias") or p.get("name") or f"Player {slot}"

    def _data_package_request(self) -> Optional[dict]:
        games = sorted({g for g in self.slot_game.values() if g} - self._requested)
        # Always ask for games we have no table for.  Kya is re-requested too so the
        # server's table (the source of truth for this seed) overrides the bundled one.
        if not games:
            return None
        self._requested.update(games)
        return {"cmd": "GetDataPackage", "games": games}

    def on_data_package(self, packet: dict) -> None:
        games = (packet.get("data") or {}).get("games", {})
        for game, data in games.items():
            self.item_names[game] = {int(v): k for k, v in data.get("item_name_to_id", {}).items()}
            self.location_names[game] = {int(v): k for k, v in data.get("location_name_to_id", {}).items()}

    # ---- name lookups ------------------------------------------------------------------------
    def player_name(self, slot: int) -> str:
        return self.slot_names.get(int(slot), f"Player {slot}")

    def item_name(self, item_id: int, slot: int) -> str:
        game = self.slot_game.get(int(slot), "")
        name = self.item_names.get(game, {}).get(int(item_id))
        if name:
            return name
        return f"Unknown item ({item_id})"  # visible, but never the confusing bare "Item N"

    def location_name(self, loc_id: int, slot: int) -> str:
        game = self.slot_game.get(int(slot), "")
        name = self.location_names.get(game, {}).get(int(loc_id))
        if name:
            if game == self.kya_game and self.kya_location_display:
                try:
                    return self.kya_location_display(name)
                except Exception:
                    pass
            return name
        return f"Unknown location ({loc_id})"

    def render_parts(self, packet: dict, fallback: str = "") -> str:
        """Rebuild the feed line from typed PrintJSON parts, resolving IDs per game."""
        out = []
        for part in packet.get("data", []):
            if not isinstance(part, dict):
                continue
            ptype, text = part.get("type"), str(part.get("text", ""))
            try:
                if ptype == "player_id":
                    text = self.player_name(int(text))
                elif ptype == "item_id" and part.get("player") is not None:
                    text = self.item_name(int(text), part["player"])
                elif ptype == "location_id" and part.get("player") is not None:
                    text = self.location_name(int(text), part["player"])
            except (TypeError, ValueError):
                pass
            out.append(text)
        return "".join(out) or fallback

    # ---- formatting ---------------------------------------------------------------------------
    def format_overlay(self, packet: dict) -> Optional[str]:
        """Return popup text for an ItemSend / ItemCheat / Hint packet, else None."""
        ptype = packet.get("type")
        if ptype not in ("ItemSend", "ItemCheat", "Hint"):
            return None

        item = packet.get("item") or {}
        receiver = packet.get("receiving")
        if receiver is None:
            receiver = item.get("player")
        # For ItemSend, NetworkItem.player is the slot that FOUND (sent) the item.
        # For ItemCheat it is the slot that owns the item; both are the "sender" here.
        sender = item.get("player")
        if receiver is None or sender is None or "item" not in item:
            return None

        item_txt = self.item_name(item["item"], receiver)       # item lives in receiver's game
        loc_txt = self.location_name(item["location"], sender)  # location lives in sender's game
        recv_txt = self.player_name(receiver)
        send_txt = self.player_name(sender)

        if ptype == "ItemCheat":
            return f"{recv_txt} was given {item_txt}"
        if ptype == "Hint":
            return f"{item_txt} for {recv_txt} is at {loc_txt} in {send_txt}'s world"
        if sender == receiver:
            return f"{send_txt} found their {item_txt} ({loc_txt})"
        return f"{send_txt} sent {item_txt} to {recv_txt} ({loc_txt})"
