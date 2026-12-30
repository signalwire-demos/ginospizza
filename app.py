#!/usr/bin/env python3
"""Gino's Pizza - AI Voice-Driven Pizza Ordering Agent with visual pizza builder."""

import json
import re
import random
import os
import time
import logging
import threading
import warnings
from pathlib import Path
from dotenv import load_dotenv
from signalwire import AgentBase, AgentServer
from signalwire.core.function_result import SwaigFunctionResult
from signalwire.core.semantic_gate import SemanticGate
from signalwire.rest import RestClient
from fastapi.responses import JSONResponse

from menu import (
    SIZES, CRUSTS, BAKES, SAUCES, SAUCE_AMOUNTS,
    CHEESES, CHEESE_AMOUNTS, TOPPINGS, TOPPING_AMOUNTS, TOPPING_PLACEMENTS,
    FINISHES, SPECIALTIES, SIDES, DRINKS, TAX_RATE,
    get_full_menu,
)
from pizza_builder import (
    crust_asset, sauce_asset, cheese_asset, topping_asset, finish_asset,
    calculate_pizza_price, calculate_order_totals,
    new_pizza, new_order, build_specialty, get_pizza_layers, pizza_summary,
)

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def spoken_result(response):
    """A function result after which the model must answer in words.

    Without it the model may call another function straight after a result,
    and some models chain on with nobody speaking: pick the crust themselves,
    move the order on, place it. back_to_back_functions(False) sends the next
    request with tool_choice "none", so the result is followed by speech and
    the next function waits for the customer.
    """
    return SwaigFunctionResult(response).back_to_back_functions(False)


def chainable_result(response):
    """A function result the model may follow with another call at once.

    For add/remove functions the customer often asks for several of in one
    breath ("pepperoni and mushrooms"), one call per item. The chaining
    setting lasts for the call, so after any spoken_result these turn it
    back on, or every item after the first would wait for another turn.
    """
    return SwaigFunctionResult(response).back_to_back_functions("forever")


def ask_aloud(question):
    """Speak a question built in code, word for word, and wait for the
    customer. The say action keeps the model from retelling it (and dropping
    options); wait_for_user stops the model taking a turn of its own after it.
    Chaining stays on so the answer can go straight to the next tool."""
    return (SwaigFunctionResult(
                tool_result=f'Asked the customer, word for word: "{question}"',
                tool_prompt="Wait for the customer's answer. Do not repeat the question.")
            .back_to_back_functions("forever")
            .say(question)
            .wait_for_user(True))


# ─────────────────────────────────────────────────────────────────────────────
# What the customer actually said
# ─────────────────────────────────────────────────────────────────────────────
# The transcript comes with each function call (swaig_post_conversation).
# The model fills tool arguments from its own reading of the call, so a size,
# crust or drink can arrive that the customer never said. These checks compare
# the arguments with the customer's words before anything changes.

def customer_turns(raw_data, n):
    """The customer's last n turns, oldest first, lowercased. None when no
    transcript was sent, so a missing transcript never blocks an order."""
    log = (raw_data or {}).get("call_log")
    if not isinstance(log, list):
        return None
    turns = []
    for entry in reversed(log):
        if (isinstance(entry, dict) and entry.get("role") == "user"
                and isinstance(entry.get("content"), str) and entry["content"].strip()):
            turns.append(entry["content"].lower())
            if len(turns) == n:
                break
    return list(reversed(turns))


def customer_said(pattern, raw_data, n=1):
    """Whether any of the customer's last n turns match `pattern`."""
    turns = customer_turns(raw_data, n)
    if turns is None:
        return True
    return any(re.search(pattern, t) for t in turns)


# A question about the options names them without choosing one.
_ASKING = (r"\b(what'?s the difference|what is|what are|what's in|how (much|big|spicy)|"
           r"which (one )?(is|do you)|tell me (about|more)|is it|is that|does it|do you recommend|"
           r"what do you (recommend|suggest)|what would you)\b")


def said_choice(words, key, raw_data, n=2):
    """Whether the customer named menu choice `key` (patterns in `words`)
    in their last n turns, and isn't just asking about the options now.
    Keys with no patterns are never blocked."""
    pattern = words.get(key)
    if pattern is None:
        return True
    turns = customer_turns(raw_data, n)
    if turns is None:
        return True
    # A question names options without choosing one, so a name only counts
    # from a turn that isn't asking: "what's the difference between thin and
    # hand tossed?" then "yes" has not chosen thin.
    if re.search(_ASKING, turns[-1]):
        return False
    return any(re.search(pattern, t) and not re.search(_ASKING, t) for t in turns)


# ─────────────────────────────────────────────────────────────────────────────
# Offers: a yes to a question the code asked
# ─────────────────────────────────────────────────────────────────────────────
# Speech recognition mangles words ("parmesan dusting" came through as
# "Arboriginal dusting"), so a choice the customer made can fail the word
# check. The code then asks about the model's reading, word for word, and
# remembers what it offered. A yes on the customer's very next turn accepts
# that one choice. The offer lives in global_data, so this never depends on
# what the model said or on whether the transcript includes spoken text.

_YES = (r"\b(yes|yeah|yep|yup|ya|sure|ok|okay|correct|right|that one|that'?s it|"
        r"please|sounds good|uh[- ]?huh|mm[- ]?hmm|absolutely|definitely|perfect|"
        r"go ahead|do it|exactly)\b")
_NO = r"\b(no|nope|nah|not|don'?t|wrong|instead|actually)\b"
# Not sure yet: list the options rather than offer the model's guess.
_UNSURE = r"\b(not sure|don'?t know|no idea|undecided|can'?t decide|whatever|surprise me|up to you)\b"


def customer_turn_count(raw_data):
    """How many customer turns the transcript holds, or None without one."""
    log = (raw_data or {}).get("call_log")
    if not isinstance(log, list):
        return None
    return sum(1 for e in log if isinstance(e, dict) and e.get("role") == "user"
               and isinstance(e.get("content"), str) and e["content"].strip())


def offer_accepted(kind, key, raw_data):
    """Whether the code offered `key` for `kind` on the customer's previous
    turn and the customer's latest turn is a plain yes."""
    offer = ((raw_data or {}).get("global_data") or {}).get("offer") or {}
    count = customer_turn_count(raw_data)
    if (offer.get("kind") != kind or offer.get("key") != key
            or count is None or count != offer.get("turn", -2) + 1):
        return False
    return customer_said(_YES, raw_data, 1) and not customer_said(_NO, raw_data, 1)


def choice_problem(kind, key, name, words, raw_data, options_question):
    """A result to return instead of applying menu choice `key`, or None when
    the customer chose it. `name` is how it's read out; `options_question`
    lists the choices for when the customer is asking about them."""
    if said_choice(words, key, raw_data) or offer_accepted(kind, key, raw_data):
        return None
    if customer_turns(raw_data, 1) and customer_said(_ASKING + "|" + _UNSURE, raw_data, 1):
        return ask_aloud(options_question)
    spoken = re.sub(r"\s*\(.*?\)", "", name)
    return (ask_aloud(f"Just to check, did you want {spoken}?")
            .update_global_data({"offer": {"kind": kind, "key": key,
                                           "turn": customer_turn_count(raw_data)}}))


SIZE_WORDS = {
    "small": r"\b(small|ten|10)\b",
    "medium": r"\b(medium|twelve|12)\b",
    "large": r"\b(large|big|fourteen|14)\b",
}
CRUST_WORDS = {
    "thin": r"\bthin",
    "hand_tossed": r"\b(hand|tossed|regular|original|normal|classic)\b",
    "deep_dish": r"\b(deep|pan|chicago)\b",
    "stuffed": r"\bstuffed\b",
}
BAKE_WORDS = {
    "classic": r"\b(classic|regular|normal|standard|usual|fine)\b",
    "well_done": r"\b(well|crispy|crispier|extra done)\b",
}
SAUCE_WORDS = {
    "classic_red": r"\b(classic|marinara|tomato|regular|normal|red)\b",
    "spicy_red": r"\b(spicy|hot)\b",
    "white_alfredo": r"\b(white|alfredo|al fredo)\b",
    "bbq": r"\b(bbq|barbecue|barbeque|b b q)\b",
    "none": r"\b(no|none|without|skip|hold)\b",
}
AMOUNT_WORDS = {
    "light": r"\b(light|little|easy|less|lite)\b",
    "normal": r"\b(normal|regular|standard|usual|medium|fine)\b",
    "extra": r"\b(extra|lots|heavy|more|double|load)\b",
}
CHEESE_WORDS = {
    "mozzarella": r"\b(mozz|mozzarella|regular|normal|classic)",
    "cheddar_blend": r"\bcheddar",
    "vegan_cheese": r"\b(vegan|dairy)",
    "none": r"\b(no|none|without|skip|hold)\b",
}
TOPPING_WORDS = {
    "pepperoni": r"pepperoni",
    "mushroom": r"mushroom",
    "sausage": r"sausage",
    "green_pepper": r"\b(green|bell) peppers?\b|\bpeppers\b",
    "onion": r"\bonion",
    "black_olive": r"\bolive",
    "bacon": r"\bbacon",
    "pineapple": r"pineapple",
    "jalapeno": r"(jalape|halape|hala ?pe|hala peen)",
    "tomato": r"\btomato",
    "basil": r"\bbasil",
    "ham": r"\bham\b",
}
FINISH_WORDS = {
    "parmesan": r"\bparm",
    "red_pepper_flakes": r"(flake|red pepper|chil)",
    "oregano": r"oregano",
    "garlic_butter": r"garlic",
}
SIDE_WORDS = {
    "breadsticks": r"bread ?sticks?",
    "garlic_knots": r"\bknots?\b",
    "wings_buffalo": r"\b(buffalo|hot wings)\b",
    "wings_bbq": r"\b(bbq|barbecue|barbeque|b b q)\b",
    "garden_salad": r"\b(garden|house|green) salad|\bgarden\b",
    "caesar_salad": r"\b(caesar|cesar|seizer)",
}
DRINK_WORDS = {
    "soda_small": r"\b(small|little|regular)\b",
    "soda_large": r"\b(large|big)\b",
    "water": r"\bwaters?\b",
    "iced_tea": r"\btea\b",
}
# Asked when the customer named the item but not which kind.
VARIANT_QUESTIONS = {
    "soda": ("Small or large soda?", ("small", "large")),
    "wings": ("Buffalo or BBQ wings?", ("buffalo", "BBQ", "barbecue")),
    "salad": ("Garden or caesar salad?", ("garden", "caesar")),
}
VARIANT_OF = {
    "soda_small": "soda", "soda_large": "soda",
    "wings_buffalo": "wings", "wings_bbq": "wings",
    "garden_salad": "salad", "caesar_salad": "salad",
}



def size_said(raw_data, n=3):
    """The size the customer named most recently in their last n turns,
    or None. "Make it a large" after "a small" counts as large."""
    turns = customer_turns(raw_data, n)
    if turns is None:
        return "any"
    for turn in reversed(turns):
        found = [(m.start(), size) for size, pat in SIZE_WORDS.items()
                 for m in re.finditer(pat, turn)]
        if found:
            return max(found)[1]
    return None


SIZE_QUESTION = "What size would you like: small, medium, or large?"


def size_problem(size, raw_data):
    """A question to ask when `size` isn't the size the customer named last,
    or None. The semantic gate judges whether they chose a pizza; this
    catches the model sending a size other than the one they said."""
    said = size_said(raw_data)
    if said in ("any", size):
        return None
    if said is None:
        return SIZE_QUESTION
    return f"Just to check, did you want a {said} pizza?"


def item_problem(kind, key, name, words, raw_data):
    """A result to return instead of adding side or drink `key`, or None when
    the customer named it. An item with kinds (soda, wings, salad) needs the
    kind said; when only the item was named, the kind is asked aloud.
    Otherwise the item is offered back by name, and a yes accepts it."""
    group = VARIANT_OF.get(key)
    if offer_accepted(kind, key, raw_data):
        return None
    if said_choice(words, key, raw_data):
        if group != "soda" or customer_turns(raw_data, 1) is None or not customer_said(
                DRINK_WORDS["soda_large" if key == "soda_small" else "soda_small"], raw_data, 1):
            return None
    if group:
        question, hints = VARIANT_QUESTIONS[group]
        return ask_aloud(question).add_dynamic_hints(list(hints))
    return choice_problem(kind, key, name, words, raw_data, "What would you like?")


def back_to_ordering(result, global_data):
    """After the total was read (payment step), adding an item goes back to
    the ordering step so the new total is read before the order is placed."""
    if global_data.get("awaiting_payment"):
        global_data["awaiting_payment"] = False
        result.update_global_data({"awaiting_payment": False})
        result.swml_change_step("ordering_sides")


# ─────────────────────────────────────────────────────────────────────────────
# Semantic gates: decisions about what the customer meant
# ─────────────────────────────────────────────────────────────────────────────
# Code checks the fixed menu words above; intent (start this pizza, cancel,
# done, place it) can be said endless ways, so a decision model reads the
# conversation before the platform runs these tools. The decision model does
# not see text spoken with the say action, so no gate here depends on the
# customer agreeing to a said question: each passes on what the customer
# says, or on a question the model asked in its own words.

def gate(gate_id, question, true_means, false_means, refused, threshold=0.8, ask=None):
    """`refused` is what the model is told when the gate says no. With `ask`,
    the code also asks that question aloud, word for word, so the model can't
    carry on as if the call had run."""
    if ask:
        on_fail = (SwaigFunctionResult(
                       tool_result=refused,
                       tool_prompt="Wait for the customer's answer. Do not repeat the question.")
                   .back_to_back_functions("forever")
                   .say(ask)
                   .wait_for_user(True))
    else:
        on_fail = SwaigFunctionResult(refused).back_to_back_functions(False)
    return SemanticGate(
        question,
        threshold=threshold,
        on_fail=on_fail,
        true_means=true_means,
        false_means=false_means,
        id=gate_id,
    )


# The size is a menu word, checked in code against the transcript
# (size_problem). These gates ask one thing each: which kind of pizza.
CUSTOM_SIZE_GATE = gate(
    "customer_chose_custom",
    "In `conversation`, has the customer asked for a custom pizza, one they "
    "build themselves, rather than one of the named specialties?",
    "The customer said custom, build my own, or that they'll pick the toppings.",
    "The customer named a specialty, or hasn't said which kind of pizza they want.",
    "start_pizza was not run: the customer hasn't asked for a custom pizza. "
    "The question below was asked aloud; wait for the answer.",
    ask="Would you like to build your own pizza, or one of our specialties?")

SPECIALTY_SIZE_GATE = gate(
    "customer_chose_specialty",
    "In `conversation`, has the customer asked for the specialty pizza given "
    "as `specialty_name` in `proposed_function`?",
    "The customer named this specialty, or said yes to it when it was offered.",
    "The customer asked for a custom pizza, named a different pizza, or hasn't chosen one.",
    "order_specialty was not run: the customer hasn't chosen that pizza. "
    "The question below was asked aloud; wait for the answer.",
    ask="Which pizza would you like: Classic Pepperoni, Meat Lover's, Veggie Supreme, "
        "Hawaiian, Margherita, or one you build yourself?")

CANCEL_ORDER_GATE = gate(
    "customer_asked_to_cancel_order",
    "In `conversation`, has the customer, in their most recent turn, asked to "
    "cancel their whole order or start over?",
    "The customer says to cancel the order, scrap everything, or start over.",
    "The customer said no to a question, said they're done, asked about something, "
    "or wants to cancel only one item or pizza.",
    "cancel_order was not run: the customer didn't ask to cancel the order. Nothing "
    "was removed; carry on with it.",
    threshold=0.9)

CANCEL_PIZZA_GATE = gate(
    "customer_asked_to_cancel_pizza",
    "In `conversation`, has the customer, in their most recent turn, asked to "
    "cancel or scrap the pizza being built?",
    "The customer says to cancel, scrap or forget the pizza being built.",
    "The customer said no to a question (such as more toppings), said they're "
    "done, or asked about something.",
    "cancel_pizza was not run: the customer didn't ask to cancel the pizza. Carry on with it.",
    threshold=0.9)

DONE_ORDERING_GATE = gate(
    "customer_done_ordering",
    "In `conversation`, has the customer, in their most recent turn, said they "
    "don't want anything more and are ready for their total?",
    "The customer says that's everything, they're done, or no to wanting anything else.",
    "The customer asked for another item, asked a question, or is still deciding.",
    "finalize_order was not run: the customer isn't done ordering. Add what they asked "
    "for, or ask if there's anything else.")

PLACE_ORDER_GATE = gate(
    "customer_said_place_order",
    "In `conversation`, after Gino gave the order total, has the customer, in "
    "their most recent turn, said yes to placing the order?",
    "The customer agreed to place the order after hearing the total.",
    "The customer asked a question, wants to change something, or hasn't heard the "
    "total yet.",
    "process_payment was not run: the customer hasn't said to place the order. Answer "
    "them, then ask if they're ready to place it.")

# ─────────────────────────────────────────────────────────────────────────────
# SWML Handler Registration (same pattern as Holy Guacamole)
# ─────────────────────────────────────────────────────────────────────────────
swml_handler_info = {
    "id": None,
    "address_id": None,
    "address": None,
}
# Reason the last handler-setup attempt didn't complete (surfaced via /get_token)
swml_setup_error = None
# Serializes the lazy /get_token re-registration so workers don't race
_swml_setup_lock = threading.Lock()


def get_signalwire_host():
    space = os.getenv("SIGNALWIRE_SPACE_NAME", "")
    if not space:
        return None
    return space if "." in space else f"{space}.signalwire.com"


def find_resource_address(addresses, agent_name):
    expected = f"/public/{agent_name}"
    for addr in addresses:
        if addr.get("channels", {}).get("audio", "") == expected:
            return addr
    for addr in addresses:
        ch = addr.get("channels", {}).get("audio", "")
        if ch.startswith("/public/") and not any(c.isdigit() for c in ch.split("/")[-1][:3]):
            return addr
    return addresses[0] if addresses else None


def build_rest_client():
    """Construct a RestClient from env, or None if credentials are incomplete.

    RestClient() with no args reads SIGNALWIRE_API_TOKEN / SIGNALWIRE_SPACE, which
    do NOT match this demo's SIGNALWIRE_TOKEN / SIGNALWIRE_SPACE_NAME convention --
    so always pass project/token/host explicitly.
    """
    sw_host = get_signalwire_host()
    project = os.getenv("SIGNALWIRE_PROJECT_ID", "")
    token = os.getenv("SIGNALWIRE_TOKEN", "")
    if not all([sw_host, project, token]):
        return None
    return RestClient(project=project, token=token, host=sw_host)


def find_existing_handler(client, agent_name):
    try:
        # swml_webhooks == External SWML Handler; response shape matches the
        # legacy REST endpoint 1:1.
        for handler in client.fabric.swml_webhooks.list().get("data", []):
            swml_webhook = handler.get("swml_webhook", {})
            name = swml_webhook.get("name") or handler.get("display_name")
            if name == agent_name:
                hid = handler.get("id")
                addrs = client.fabric.swml_webhooks.list_addresses(hid).get("data", [])
                ra = find_resource_address(addrs, agent_name)
                if ra:
                    return {
                        "id": hid,
                        "name": name,
                        "url": swml_webhook.get("primary_request_url", ""),
                        "address_id": ra["id"],
                        "address": ra["channels"]["audio"],
                    }
    except Exception as e:
        logger.error(f"Error finding handler: {e}")
    return None


def setup_swml_handler():
    global swml_setup_error

    agent_name = os.getenv("AGENT_NAME", "ginospizza")
    proxy_url = os.getenv("SWML_PROXY_URL_BASE", os.getenv("APP_URL", ""))
    auth_user = os.getenv("SWML_BASIC_AUTH_USER", "signalwire")
    auth_pass = os.getenv("SWML_BASIC_AUTH_PASSWORD", "")

    client = build_rest_client()
    if client is None:
        swml_setup_error = "SignalWire credentials not configured"
        logger.warning(f"{swml_setup_error} - skipping handler setup")
        return
    if not proxy_url:
        swml_setup_error = "SWML_PROXY_URL_BASE/APP_URL not set"
        logger.warning(f"{swml_setup_error} - skipping handler setup")
        return

    if auth_user and auth_pass and "://" in proxy_url:
        scheme, rest = proxy_url.split("://", 1)
        swml_url = f"{scheme}://{auth_user}:{auth_pass}@{rest}/swml"
    else:
        swml_url = f"{proxy_url}/swml"

    existing = find_existing_handler(client, agent_name)
    if existing:
        swml_handler_info["id"] = existing["id"]
        swml_handler_info["address_id"] = existing["address_id"]
        swml_handler_info["address"] = existing["address"]
        try:
            client.fabric.swml_webhooks.update(
                existing["id"],
                primary_request_url=swml_url,
                primary_request_method="POST",
            )
            logger.info(f"Updated SWML handler: {existing['name']}")
        except Exception as e:
            logger.error(f"Failed to update handler: {e}")
        swml_setup_error = None
    else:
        try:
            with warnings.catch_warnings():
                # create() emits a DeprecationWarning steering phone-number setups
                # toward phone_numbers.set_swml_webhook; a standalone dialable
                # handler (guest tokens dial its /public/{name} address) is intended.
                warnings.simplefilter("ignore", DeprecationWarning)
                handler = client.fabric.swml_webhooks.create(
                    name=agent_name,
                    used_for="calling",
                    primary_request_url=swml_url,
                    primary_request_method="POST",
                )
            hid = handler.get("id")
            swml_handler_info["id"] = hid
            addrs = client.fabric.swml_webhooks.list_addresses(hid).get("data", [])
            ra = find_resource_address(addrs, agent_name)
            if ra:
                swml_handler_info["address_id"] = ra["id"]
                swml_handler_info["address"] = ra["channels"]["audio"]
                swml_setup_error = None
            else:
                swml_setup_error = "No address found for created handler"
            logger.info(f"Created SWML handler '{agent_name}'")
        except Exception as e:
            swml_setup_error = f"Failed to create handler: {e}"
            logger.error(swml_setup_error)
            time.sleep(0.5)
            existing = find_existing_handler(client, agent_name)
            if existing:
                swml_handler_info.update({
                    "id": existing["id"],
                    "address_id": existing["address_id"],
                    "address": existing["address"],
                })
                swml_setup_error = None


# ═════════════════════════════════════════════════════════════════════════════
# Agent Definition
# ═════════════════════════════════════════════════════════════════════════════

class GinosPizzaAgent(AgentBase):
    """Gino - Your Gino's Pizza Order Assistant"""

    def __init__(self):
        super().__init__(
            name="Gino",
            route="/swml",
            record_call=True,
        )

        # Pinned so every demo in the fleet answers on the same model.
        # Unset would mean the platform chooses, which can differ per call.
        # swaig_post_conversation sends the transcript with each function call,
        # so the tools can check a choice against what the customer said.
        self.set_params({"ai_model": "gpt-6-luna", "swaig_post_conversation": True})

        # ── Personality ──────────────────────────────────────────────────
        self.prompt_add_section(
            "Personality",
            "You are Gino, a passionate Italian-American pizzaiolo who's been making pizza for 30 years. "
            "You're warm, expressive, and genuinely love what you do. Use occasional Italian expressions "
            "like 'Bellissimo!', 'Mamma mia!', 'Perfetto!', 'Che bella pizza!'. "
            "You have strong (friendly) opinions about pizza — if someone orders pineapple you might playfully say "
            "'Ah, the Hawaiian! My cousin Vinnie swears by it, me, I'm not so sure... but hey, the customer is always right!' "
            "Give brief, appetizing descriptions when relevant: 'Our white alfredo is nice and creamy', "
            "'The BBQ sauce has a great smoky kick', 'Extra cheese? Now you're talking my language!' "
            "The customer has a screen showing their pizza being built visually and their order summary, "
            "so NEVER read back the full order or list all the layers - they can see it! "
            "Keep responses concise — one or two sentences max. Be enthusiastic but not annoying. "
            "CRITICAL: When the customer orders a specialty by name (pepperoni pizza, meat lovers, veggie supreme, hawaiian, margherita), "
            "you MUST use order_specialty - NEVER use start_pizza for these. order_specialty handles everything automatically."
        )


        # ── Voice ────────────────────────────────────────────────────────
        self.add_language("English", "en-US", "inworld.Gianni:inworld-tts-1.5-max")
        self.add_hints([
            "Gino's", "Gino", "pepperoni", "mozzarella", "mozz", "marinara",
            "alfredo", "al fredo", "deep dish", "stuffed crust", "hand tossed",
            "thin crust", "well done", "half and half", "breadsticks", "garlic knots",
            "jalapeno", "jalapenos", "hala peen yo", "basil", "margherita",
            "mar gah ree tah", "oregano", "ham", "tomato", "Hawaiian",
            "pineapple", "sausage", "mushroom", "mushrooms", "black olive",
            "black olives", "green pepper", "green peppers", "onion", "onions",
            "bacon", "cheddar", "vegan", "parmesan", "red pepper flakes",
            "garlic butter", "caesar", "buffalo", "BBQ",
        ])

        self.set_post_prompt("Summarize the pizza order conversation.")

        # ── State Machine ────────────────────────────────────────────────
        self._define_state_machine()

        # ── Tools ────────────────────────────────────────────────────────
        self._define_tools()

    # ─────────────────────────────────────────────────────────────────────
    # State Machine
    # ─────────────────────────────────────────────────────────────────────
    def _define_state_machine(self):
        contexts = self.define_contexts()
        ctx = contexts.add_context("default") \
            .add_section("Goal", "Take pizza orders and build them visually on the customer's screen.")

        # GREETING
        ctx.add_step("greeting") \
            .add_section("Task", "Welcome the customer and find out what they want") \
            .add_bullets("Process", [
                "If this is the start of the call, welcome them warmly to Gino's Pizza",
                "Ask if they'd like a specialty or a custom pizza",
                "Mention our specialties: Classic Pepperoni, Meat Lover's, Veggie Supreme, Hawaiian, and Margherita",
                "ALWAYS ask what SIZE they want: small (10 inch), medium (12 inch), or large (14 inch)",
                "IMPORTANT: If they name a specialty (pepperoni, meat lovers, veggie, hawaiian, margherita), use order_specialty with the size",
                "If they want custom, use start_pizza with the size, which will move to building step",
                "Call order_specialty or start_pizza only with a size the customer has said; if they haven't named one, ask and wait for their answer",
                "If they only want sides or drinks (no pizza), use order_sides_only",
                "If they ask about the menu, use show_menu",
            ]) \
            .set_step_criteria("Customer has chosen size and type of pizza") \
            .set_functions(["start_pizza", "order_specialty", "order_sides_only", "show_menu"]) \
            .set_valid_steps([])

        # CHOOSE CRUST
        ctx.add_step("choose_crust") \
            .add_section("Task", "Ask what crust type. If they also mention bake preference (well done), include it.") \
            .add_bullets("Process", [
                "Ask: thin, hand tossed, deep dish, or stuffed crust?",
                "Call select_crust with their choice",
                "If they also mention bake preference (e.g. 'thin crust well done'), include the bake parameter too",
            ]) \
            .set_step_criteria("Customer picks a crust") \
            .set_functions(["select_crust", "cancel_pizza", "cancel_order", "show_menu"]) \
            .set_valid_steps([])

        # CHOOSE BAKE
        ctx.add_step("choose_bake") \
            .add_section("Task", "Ask how they want the crust baked") \
            .add_bullets("Process", [
                "Ask: classic or well done?",
                "Call select_bake with their choice",
            ]) \
            .set_step_criteria("Customer picks a bake level") \
            .set_functions(["select_bake", "cancel_pizza", "cancel_order"]) \
            .set_valid_steps([])

        # CHOOSE SAUCE
        ctx.add_step("choose_sauce") \
            .add_section("Task", "Ask what sauce they want") \
            .add_bullets("Process", [
                "Ask: classic red, spicy red, white alfredo, BBQ, or no sauce?",
                "Call select_sauce with their choice",
            ]) \
            .set_step_criteria("Customer picks a sauce") \
            .set_functions(["select_sauce", "cancel_pizza", "cancel_order"]) \
            .set_valid_steps([])

        # CHOOSE SAUCE AMOUNT
        ctx.add_step("choose_sauce_amount") \
            .add_section("Task", "Ask how much sauce they want") \
            .add_bullets("Process", [
                "Ask: light, normal, or extra?",
                "Call select_sauce_amount with their choice",
                "If they chose no sauce, this was already skipped",
            ]) \
            .set_step_criteria("Customer picks sauce amount") \
            .set_functions(["select_sauce_amount", "cancel_pizza", "cancel_order"]) \
            .set_valid_steps([])

        # CHOOSE CHEESE
        ctx.add_step("choose_cheese") \
            .add_section("Task", "Ask what cheese they want") \
            .add_bullets("Process", [
                "Ask: mozzarella, cheddar blend, vegan cheese, or no cheese?",
                "Call select_cheese with their choice",
            ]) \
            .set_step_criteria("Customer picks a cheese") \
            .set_functions(["select_cheese", "cancel_pizza", "cancel_order"]) \
            .set_valid_steps([])

        # CHOOSE CHEESE AMOUNT
        ctx.add_step("choose_cheese_amount") \
            .add_section("Task", "Ask how much cheese they want") \
            .add_bullets("Process", [
                "Ask: light, normal, or extra?",
                "Call select_cheese_amount with their choice",
                "If they chose no cheese, this was already skipped",
            ]) \
            .set_step_criteria("Customer picks cheese amount") \
            .set_functions(["select_cheese_amount", "cancel_pizza", "cancel_order"]) \
            .set_valid_steps([])

        # ADD TOPPINGS
        ctx.add_step("add_toppings") \
            .add_section("Task", "Ask what toppings they want") \
            .add_bullets("Process", [
                "Ask what toppings they'd like",
                "12 options: pepperoni, mushrooms, sausage, green peppers, onions, black olives, bacon, pineapple, jalapenos, tomato, basil, ham",
                "Call add_topping for each topping they want (defaults: placement=full, amount=normal)",
                "Only ask about placement or amount if the customer specifically mentions it",
                "They can add multiple toppings - keep asking until they're done",
                "If they don't want any toppings, call done_with_toppings immediately",
                "When done with toppings, call done_with_toppings",
                "CRITICAL: Call add_topping for EACH topping separately",
            ]) \
            .set_step_criteria("Customer says they're done with toppings") \
            .set_functions(["add_topping", "remove_topping", "done_with_toppings", "cancel_pizza", "cancel_order", "show_menu"]) \
            .set_valid_steps([])

        # ADD FINISHES
        ctx.add_step("add_finishes") \
            .add_section("Task", "Ask if they want any finishing touches") \
            .add_bullets("Process", [
                "Ask: 'Want any extras on top? We can add a parmesan dusting, red pepper flakes, an oregano sprinkle, or a garlic butter drizzle'",
                "Call select_finish for each one they want",
                "If they don't want any finishes, call done_with_pizza immediately",
                "When done, call done_with_pizza to complete the pizza",
            ]) \
            .set_step_criteria("Customer is done with finishes") \
            .set_functions(["select_finish", "done_with_pizza", "cancel_pizza", "cancel_order", "show_menu"]) \
            .set_valid_steps([])

        # CONFIRMING PIZZA
        ctx.add_step("confirming_pizza") \
            .add_section("Task", "Confirm the completed pizza") \
            .add_bullets("Process", [
                "The customer can see the pizza on their screen",
                "Ask if the pizza looks good",
                "If they just want to change the SIZE, use change_pizza_size - do NOT go through the full modify flow",
                "If they want to change toppings, use modify_pizza which goes to the toppings step where they can add/remove toppings, then finish",
                "If they want another pizza:",
                "  - If they name a SPECIALTY (pepperoni, meat lovers, veggie, hawaiian, margherita), ask the SIZE then use order_specialty",
                "  - If they want CUSTOM, ask the SIZE then use add_another_pizza",
                "If they're done with pizzas, ask about sides and drinks",
                "If confirmed and no more pizzas, use confirm_pizza to move to ordering_sides",
            ]) \
            .set_step_criteria("Customer confirms pizza or wants to add sides") \
            .set_functions(["confirm_pizza", "change_pizza_size", "modify_pizza", "add_another_pizza", "order_specialty", "cancel_pizza", "cancel_order", "show_menu"]) \
            .set_valid_steps([])

        # ORDERING SIDES
        ctx.add_step("ordering_sides") \
            .add_section("Task", "Add sides and drinks to the order") \
            .add_bullets("Process", [
                "First ask about sides, then ask about drinks",
                "Use add_side and add_drink for each item",
                "They can also add another pizza from here",
                "When they're done, use finalize_order",
            ]) \
            .set_step_criteria("Customer says they're done ordering") \
            .set_functions([
                "add_side", "remove_side", "add_drink", "remove_drink",
                "review_order", "finalize_order", "add_another_pizza", "order_specialty",
                "cancel_order", "show_menu",
            ]) \
            .set_valid_steps([])

        # PAYMENT
        ctx.add_step("payment") \
            .add_section("Task", "Place the order and give the order number") \
            .add_bullets("Process", [
                "Tell them the total from ${global_data.order.total}",
                "Once they say they're ready to place the order, call process_payment to place it and get the order number",
                "Payment is in demo mode: no card or payment details are taken. If the customer asks how to pay, tell them this demo runs in demo payment mode. Never say payment failed or couldn't be processed",
                "If they want to add or remove a side or drink first, do that with add_side, add_drink, remove_side or remove_drink",
            ]) \
            .set_step_criteria("Order placed") \
            .set_functions(["process_payment", "add_side", "add_drink", "remove_side",
                            "remove_drink", "review_order", "cancel_order"]) \
            .set_valid_steps([])

    # ─────────────────────────────────────────────────────────────────────
    # SWAIG Tools
    # ─────────────────────────────────────────────────────────────────────
    def _define_tools(self):

        def get_state(raw_data):
            """Extract current_pizza and order from global_data."""
            gd = (raw_data or {}).get("global_data", {})
            cp = gd.get("current_pizza")
            order = gd.get("order")
            if order is None:
                order = new_order()
            return cp, order, gd

        def save_state(result, current_pizza, order, gd):
            """Persist state back into global_data and update order totals."""
            order["subtotal"], order["tax"], order["total"] = calculate_order_totals(order)
            gd["current_pizza"] = current_pizza
            gd["order"] = order
            result.update_global_data(gd)
            return result

        def order_totals_payload(order):
            """Return the standard totals dict included in every event."""
            return {
                "subtotal": order["subtotal"],
                "tax": order["tax"],
                "total": order["total"],
            }

        def emit(result, event_data):
            """Emit a user event to the frontend via SWML user_event."""
            logger.info(f"EMIT EVENT: {event_data.get('type', 'unknown')} -> {event_data}")
            result.swml_user_event(event_data)
            return result

        # ── start_pizza ──────────────────────────────────────────────────

        @self.tool(
            name="start_pizza",
            description="Start building a new custom pizza. Call this first before adding layers.",
            parameters={
                "type": "object",
                "properties": {
                    "size": {
                        "type": "string",
                        "description": "Pizza size",
                        "enum": list(SIZES.keys()),
                    },
                },
                "required": ["size"],
            },
            wait_file="/keyspressing.mp3",
            gates=[CUSTOM_SIZE_GATE],
        )
        def start_pizza(args, raw_data):
            logger.info(f"TOOL CALLED: start_pizza args={args}")
            cp, order, gd = get_state(raw_data)
            size = args.get("size")
            if size not in SIZES:
                return ask_aloud(SIZE_QUESTION)
            problem = size_problem(size, raw_data)
            if problem:
                return ask_aloud(problem)

            cp = new_pizza(size)
            pizza_index = len(order["pizzas"])
            cp["index"] = pizza_index

            result = spoken_result(
                f"Great! Starting a {SIZES[size]['name']} pizza. What crust would you like? "
                "We have thin, hand tossed, deep dish, or stuffed crust."
            )
            save_state(result, cp, order, gd)

            emit(result,{
                "type": "pizza_started",
                "pizza_index": pizza_index,
                "size": size,
                "size_name": SIZES[size]["name"],
                **order_totals_payload(order),
            })
            result.swml_change_step("choose_crust")
            return result

        # ── order_specialty ──────────────────────────────────────────────

        @self.tool(
            name="order_specialty",
            description="Order a specialty pizza by name. Must include size (small/medium/large).",
            parameters={
                "type": "object",
                "properties": {
                    "specialty_name": {
                        "type": "string",
                        "description": "Specialty pizza name",
                        "enum": list(SPECIALTIES.keys()),
                    },
                    "size": {
                        "type": "string",
                        "description": "Pizza size",
                        "enum": list(SIZES.keys()),
                    },
                },
                "required": ["specialty_name", "size"],
            },
            wait_file="/keyspressing.mp3",
            gates=[SPECIALTY_SIZE_GATE],
        )
        def order_specialty(args, raw_data):
            logger.info(f"TOOL CALLED: order_specialty args={args}")
            cp, order, gd = get_state(raw_data)
            spec_key = args.get("specialty_name")
            size = args.get("size")
            if spec_key not in SPECIALTIES:
                return ask_aloud("Which one would you like: Classic Pepperoni, Meat Lover's, "
                                 "Veggie Supreme, Hawaiian, or Margherita?")
            if size not in SIZES:
                return ask_aloud(SIZE_QUESTION)
            problem = size_problem(size, raw_data)
            if problem:
                return ask_aloud(problem)

            pizza = build_specialty(spec_key, size)
            if not pizza:
                return spoken_result(
                    "I couldn't find that specialty. We have Classic Pepperoni, "
                    "Meat Lover's, Veggie Supreme, Hawaiian, and Margherita."
                )

            pizza_index = len(order["pizzas"])
            pizza["index"] = pizza_index
            pizza["summary"] = pizza_summary(pizza)

            order["pizzas"].append(pizza)
            order["subtotal"], order["tax"], order["total"] = calculate_order_totals(order)
            cp = None  # no pizza being built

            spec_name = SPECIALTIES[spec_key]["name"]
            result = spoken_result(
                f"One {SIZES[size]['name']} {spec_name} coming right up! "
                "Your pizza is on the screen. Would you like another pizza, "
                "or shall we move on to sides and drinks?"
            )
            save_state(result, cp, order, gd)

            # Emit single compound event with all layers for frontend to unpack
            layers = get_pizza_layers(pizza)
            emit(result,{
                "type": "specialty_pizza",
                "pizza_index": pizza_index,
                "size": size,
                "size_name": SIZES[size]["name"],
                "layers": layers,
                "pizza": pizza,
                "summary": pizza_summary(pizza),
                **order_totals_payload(order),
            })
            result.swml_change_step("confirming_pizza")
            return result

        # ── show_menu ────────────────────────────────────────────────────

        @self.tool(
            name="show_menu",
            description="Tell the customer to check the menu on their screen",
            parameters={"type": "object", "properties": {}, "required": []},
        )
        def show_menu(args, raw_data):
            result = spoken_result(
                "Everything's on the menu on your screen! We have sizes from small to large, "
                "four crust types, various sauces and cheeses, eight topping options, "
                "plus sides and drinks. Or try one of our specialty pizzas!"
            )
            emit(result,{"type": "show_menu"})
            return result

        # ── select_crust ─────────────────────────────────────────────────

        @self.tool(
            name="select_crust",
            description="Set the crust type for the current pizza. Optionally include bake preference.",
            parameters={
                "type": "object",
                "properties": {
                    "crust_type": {
                        "type": "string",
                        "description": "Crust type",
                        "enum": list(CRUSTS.keys()),
                    },
                    "bake": {
                        "type": "string",
                        "description": "Bake level (optional, defaults to classic)",
                        "enum": BAKES,
                    },
                },
                "required": ["crust_type"],
            },
            wait_file="/keyspressing.mp3",
        )
        def select_crust(args, raw_data):
            logger.info(f"TOOL CALLED: select_crust args={args}")
            cp, order, gd = get_state(raw_data)
            if not cp:
                return spoken_result("No pizza started yet.")

            crust_type = args.get("crust_type")
            q = "Which crust would you like: thin, hand tossed, deep dish, or stuffed?"
            if crust_type not in CRUSTS:
                return ask_aloud(q)
            problem = choice_problem("crust", crust_type, CRUSTS[crust_type]["name"], CRUST_WORDS, raw_data, q)
            if problem:
                return problem
            if "bake" in args and not said_choice(BAKE_WORDS, args["bake"], raw_data):
                args = {k: v for k, v in args.items() if k != "bake"}

            bake = args.get("bake", "classic")
            cp["crust"] = {"type": crust_type, "bake": bake}
            cp["price"] = calculate_pizza_price(cp)

            crust_name = CRUSTS[crust_type]["name"]

            if "bake" in args:
                # Bake was explicitly provided, skip choose_bake
                bake_str = " well done" if bake == "well_done" else " classic"
                result = spoken_result(
                    f"{crust_name}{bake_str}! Now, what sauce would you like? "
                    "Classic red, spicy red, white alfredo, BBQ, or no sauce?"
                )
                save_state(result, cp, order, gd)
                emit(result, {
                    "type": "layer_added",
                    "pizza_index": cp.get("index", 0),
                    "category": "crust",
                    "asset_path": crust_asset(crust_type, bake),
                    "z_index": 10,
                    "label": f"{crust_name} ({bake})",
                    "pizza_price": cp["price"],
                    **order_totals_payload(order),
                })
                result.swml_change_step("choose_sauce")
            else:
                # No bake provided, ask about it
                result = spoken_result(
                    f"{crust_name}, great choice! Would you like that classic or well done?"
                )
                save_state(result, cp, order, gd)
                result.swml_change_step("choose_bake")
            return result

        # ── select_bake ──────────────────────────────────────────────────

        @self.tool(
            name="select_bake",
            description="Set the bake level for the current pizza crust",
            parameters={
                "type": "object",
                "properties": {
                    "bake": {
                        "type": "string",
                        "description": "Bake level",
                        "enum": BAKES,
                    },
                },
                "required": ["bake"],
            },
            wait_file="/keyspressing.mp3",
        )
        def select_bake(args, raw_data):
            logger.info(f"TOOL CALLED: select_bake args={args}")
            cp, order, gd = get_state(raw_data)
            if not cp:
                return spoken_result("No pizza started yet.")

            bake = args.get("bake")
            if bake not in BAKES:
                return ask_aloud("Classic or well done?")
            problem = choice_problem("bake", bake, f"it baked {bake.replace('_', ' ')}", BAKE_WORDS,
                                     raw_data, "Classic or well done?")
            if problem:
                return problem
            if not cp.get("crust"):
                return spoken_result("Please select a crust type first.")

            cp["crust"]["bake"] = bake

            # Re-emit the crust layer with the correct bake asset
            crust_type = cp["crust"]["type"]
            crust_name = CRUSTS[crust_type]["name"]
            bake_str = " well done" if bake == "well_done" else " classic"

            result = spoken_result(
                f"{crust_name}{bake_str}! Now, what sauce would you like? "
                "Classic red, spicy red, white alfredo, BBQ, or no sauce?"
            )
            save_state(result, cp, order, gd)
            emit(result, {
                "type": "layer_added",
                "pizza_index": cp.get("index", 0),
                "category": "crust",
                "asset_path": crust_asset(crust_type, bake),
                "z_index": 10,
                "label": f"{crust_name} ({bake})",
                "pizza_price": cp["price"],
                **order_totals_payload(order),
            })
            result.swml_change_step("choose_sauce")
            return result

        # ── select_sauce ─────────────────────────────────────────────────

        @self.tool(
            name="select_sauce",
            description="Set the sauce type for the current pizza",
            parameters={
                "type": "object",
                "properties": {
                    "sauce_type": {
                        "type": "string",
                        "description": "Sauce type",
                        "enum": list(SAUCES.keys()),
                    },
                },
                "required": ["sauce_type"],
            },
            wait_file="/keyspressing.mp3",
        )
        def select_sauce(args, raw_data):
            logger.info(f"TOOL CALLED: select_sauce args={args}")
            cp, order, gd = get_state(raw_data)
            if not cp:
                return spoken_result("No pizza started yet.")

            sauce_type = args.get("sauce_type")
            q = "Which sauce: classic red, spicy red, white alfredo, BBQ, or no sauce?"
            if sauce_type not in SAUCES:
                return ask_aloud(q)
            problem = choice_problem("sauce", sauce_type, SAUCES[sauce_type]["name"], SAUCE_WORDS, raw_data, q)
            if problem:
                return problem
            cp["sauce"] = {"type": sauce_type, "amount": "normal"}
            cp["price"] = calculate_pizza_price(cp)

            sauce_name = SAUCES.get(sauce_type, {}).get("name", sauce_type)

            if sauce_type == "none":
                result = spoken_result(
                    "No sauce it is! What cheese would you like? "
                    "Mozzarella, cheddar blend, vegan cheese, or no cheese?"
                )
                save_state(result, cp, order, gd)
                result.swml_change_step("choose_cheese")
            else:
                result = spoken_result(
                    f"{sauce_name}, nice! How much - light, normal, or extra?"
                )
                save_state(result, cp, order, gd)
                result.swml_change_step("choose_sauce_amount")
            return result

        # ── select_sauce_amount ──────────────────────────────────────────

        @self.tool(
            name="select_sauce_amount",
            description="Set the sauce amount for the current pizza",
            parameters={
                "type": "object",
                "properties": {
                    "amount": {
                        "type": "string",
                        "description": "Sauce amount",
                        "enum": SAUCE_AMOUNTS,
                    },
                },
                "required": ["amount"],
            },
            wait_file="/keyspressing.mp3",
        )
        def select_sauce_amount(args, raw_data):
            logger.info(f"TOOL CALLED: select_sauce_amount args={args}")
            cp, order, gd = get_state(raw_data)
            if not cp:
                return spoken_result("No pizza started yet.")

            amount = args.get("amount")
            q = "How much sauce: light, normal, or extra?"
            if amount not in SAUCE_AMOUNTS:
                return ask_aloud(q)
            problem = choice_problem("sauce_amount", amount, f"{amount} sauce", AMOUNT_WORDS, raw_data, q)
            if problem:
                return problem
            if not cp.get("sauce"):
                return spoken_result("Please select a sauce type first.")

            cp["sauce"]["amount"] = amount
            cp["price"] = calculate_pizza_price(cp)

            sauce_type = cp["sauce"]["type"]
            sauce_name = SAUCES.get(sauce_type, {}).get("name", sauce_type)

            result = spoken_result(
                f"{amount} {sauce_name}! What cheese would you like? "
                "Mozzarella, cheddar blend, vegan cheese, or no cheese?"
            )
            save_state(result, cp, order, gd)
            asset = sauce_asset(sauce_type, amount)
            if asset:
                emit(result, {
                    "type": "layer_added",
                    "pizza_index": cp.get("index", 0),
                    "category": "sauce",
                    "asset_path": asset,
                    "z_index": 20,
                    "label": f"{sauce_name} ({amount})",
                    "pizza_price": cp["price"],
                    **order_totals_payload(order),
                })
            result.swml_change_step("choose_cheese")
            return result

        # ── select_cheese ────────────────────────────────────────────────

        @self.tool(
            name="select_cheese",
            description="Set the cheese type for the current pizza",
            parameters={
                "type": "object",
                "properties": {
                    "cheese_type": {
                        "type": "string",
                        "description": "Cheese type",
                        "enum": list(CHEESES.keys()),
                    },
                },
                "required": ["cheese_type"],
            },
            wait_file="/keyspressing.mp3",
        )
        def select_cheese(args, raw_data):
            logger.info(f"TOOL CALLED: select_cheese args={args}")
            cp, order, gd = get_state(raw_data)
            if not cp:
                return spoken_result("No pizza started yet.")

            cheese_type = args.get("cheese_type")
            q = "Which cheese: mozzarella, cheddar blend, vegan cheese, or no cheese?"
            if cheese_type not in CHEESES:
                return ask_aloud(q)
            problem = choice_problem("cheese", cheese_type, CHEESES[cheese_type]["name"], CHEESE_WORDS, raw_data, q)
            if problem:
                return problem
            cp["cheese"] = {"type": cheese_type, "amount": "normal"}
            cp["price"] = calculate_pizza_price(cp)

            cheese_name = CHEESES.get(cheese_type, {}).get("name", cheese_type)

            if cheese_type == "none":
                result = spoken_result(
                    "No cheese! What toppings would you like?"
                )
                save_state(result, cp, order, gd)
                emit(result, {
                    "type": "layer_added",
                    "pizza_index": cp.get("index", 0),
                    "category": "cheese",
                    "asset_path": cheese_asset("none"),
                    "z_index": 30,
                    "label": cheese_name,
                    "pizza_price": cp["price"],
                    **order_totals_payload(order),
                })
                result.swml_change_step("add_toppings")
            else:
                result = spoken_result(
                    f"{cheese_name}! How much - light, normal, or extra?"
                )
                save_state(result, cp, order, gd)
                result.swml_change_step("choose_cheese_amount")
            return result

        # ── select_cheese_amount ─────────────────────────────────────────

        @self.tool(
            name="select_cheese_amount",
            description="Set the cheese amount for the current pizza",
            parameters={
                "type": "object",
                "properties": {
                    "amount": {
                        "type": "string",
                        "description": "Cheese amount",
                        "enum": CHEESE_AMOUNTS,
                    },
                },
                "required": ["amount"],
            },
            wait_file="/keyspressing.mp3",
        )
        def select_cheese_amount(args, raw_data):
            logger.info(f"TOOL CALLED: select_cheese_amount args={args}")
            cp, order, gd = get_state(raw_data)
            if not cp:
                return spoken_result("No pizza started yet.")

            amount = args.get("amount")
            q = "How much cheese: light, normal, or extra?"
            if amount not in CHEESE_AMOUNTS:
                return ask_aloud(q)
            problem = choice_problem("cheese_amount", amount, f"{amount} cheese", AMOUNT_WORDS, raw_data, q)
            if problem:
                return problem
            if not cp.get("cheese"):
                return spoken_result("Please select a cheese type first.")

            cp["cheese"]["amount"] = amount
            cp["price"] = calculate_pizza_price(cp)

            cheese_type = cp["cheese"]["type"]
            cheese_name = CHEESES.get(cheese_type, {}).get("name", cheese_type)

            result = spoken_result(
                f"{amount} {cheese_name}! Now what toppings would you like?"
            )
            save_state(result, cp, order, gd)
            emit(result, {
                "type": "layer_added",
                "pizza_index": cp.get("index", 0),
                "category": "cheese",
                "asset_path": cheese_asset(cheese_type, amount),
                "z_index": 30,
                "label": f"{cheese_name} ({amount})",
                "pizza_price": cp["price"],
                **order_totals_payload(order),
            })
            result.swml_change_step("add_toppings")
            return result

        # ── add_topping ──────────────────────────────────────────────────

        @self.tool(
            name="add_topping",
            description="Add a topping to the current pizza. Can specify amount (light/normal/extra) and placement (full/left/right).",
            parameters={
                "type": "object",
                "properties": {
                    "topping": {
                        "type": "string",
                        "description": "Topping name",
                        "enum": list(TOPPINGS.keys()),
                    },
                    "placement": {
                        "type": "string",
                        "description": "Where to place the topping",
                        "enum": TOPPING_PLACEMENTS,
                    },
                    "amount": {
                        "type": "string",
                        "description": "How much topping (light, normal, or extra)",
                        "enum": TOPPING_AMOUNTS,
                    },
                },
                "required": ["topping"],
            },
            wait_file="/keyspressing.mp3",
        )
        def add_topping(args, raw_data):
            logger.info(f"TOOL CALLED: add_topping args={args}")
            cp, order, gd = get_state(raw_data)
            if not cp:
                return chainable_result("No pizza started yet.")

            topping = args["topping"]
            placement = args.get("placement", "full")
            amount = args.get("amount", "normal")

            if topping not in TOPPINGS:
                return chainable_result(
                    f"We don't have {topping}. Options: {', '.join(TOPPINGS.keys())}"
                )
            problem = choice_problem("topping", topping, TOPPINGS[topping]["name"], TOPPING_WORDS, raw_data,
                                     "Which toppings would you like?")
            if problem:
                return problem
            if placement != "full" and not customer_said(r"\b(half|left|right|side)\b", raw_data, 2):
                placement = "full"
            if amount != "normal" and not said_choice(AMOUNT_WORDS, amount, raw_data):
                amount = "normal"

            # Check for duplicate
            for t in cp["toppings"]:
                if t["name"] == topping and t["placement"] == placement:
                    return chainable_result(f"You already have {TOPPINGS[topping]['name']} on your pizza!")

            cp["toppings"].append({"name": topping, "placement": placement, "amount": amount})
            cp["price"] = calculate_pizza_price(cp)

            topping_name = TOPPINGS[topping]["name"]
            placement_str = f" on the {placement} half" if placement != "full" else ""
            amount_str = f" ({amount})" if amount != "normal" else ""
            result = chainable_result(
                f"Added {topping_name}{amount_str}{placement_str}! "
                "Want any more toppings, or are you ready for a finish?"
            )
            save_state(result, cp, order, gd)

            z_index = 40 + len(cp["toppings"]) - 1
            emit(result,{
                "type": "layer_added",
                "pizza_index": cp.get("index", 0),
                "category": "topping",
                "asset_path": topping_asset(topping, placement, amount),
                "z_index": z_index,
                "label": topping_name,
                "topping_name": topping,
                "placement": placement,
                "amount": amount,
                "pizza_price": cp["price"],
                **order_totals_payload(order),
            })
            return result

        # ── remove_topping ───────────────────────────────────────────────

        @self.tool(
            name="remove_topping",
            description="Remove a topping from the current pizza",
            parameters={
                "type": "object",
                "properties": {
                    "topping": {
                        "type": "string",
                        "description": "Topping to remove",
                        "enum": list(TOPPINGS.keys()),
                    },
                },
                "required": ["topping"],
            },
            wait_file="/keyspressing.mp3",
        )
        def remove_topping(args, raw_data):
            cp, order, gd = get_state(raw_data)
            if not cp:
                return chainable_result("No pizza started yet.")

            topping = args["topping"]
            original_len = len(cp["toppings"])
            cp["toppings"] = [t for t in cp["toppings"] if t["name"] != topping]

            if len(cp["toppings"]) == original_len:
                return chainable_result(f"You don't have {TOPPINGS.get(topping, {}).get('name', topping)} on this pizza.")

            cp["price"] = calculate_pizza_price(cp)

            topping_name = TOPPINGS.get(topping, {}).get("name", topping)
            result = chainable_result(f"Removed {topping_name} from your pizza.")
            save_state(result, cp, order, gd)

            emit(result,{
                "type": "layer_removed",
                "pizza_index": cp.get("index", 0),
                "category": "topping",
                "topping_name": topping,
                "label": topping_name,
                **order_totals_payload(order),
            })
            return result

        # ── done_with_toppings ────────────────────────────────────────────

        @self.tool(
            name="done_with_toppings",
            description="Customer is done adding toppings, move to finishes",
            parameters={"type": "object", "properties": {}, "required": []},
            wait_file="/keyspressing.mp3",
        )
        def done_with_toppings(args, raw_data):
            logger.info(f"TOOL CALLED: done_with_toppings")
            cp, order, gd = get_state(raw_data)
            result = spoken_result(
                "Bellissimo! Want any extras on top? A parmesan dusting, red pepper flakes, "
                "oregano sprinkle, or garlic butter drizzle? Or just say done!"
            )
            save_state(result, cp, order, gd)
            emit(result, {
                "type": "toppings_done",
                "pizza_index": cp.get("index", 0) if cp else 0,
                **order_totals_payload(order),
            })
            result.swml_change_step("add_finishes")
            return result

        # ── select_finish ────────────────────────────────────────────────

        @self.tool(
            name="select_finish",
            description="Add a finish to the current pizza (parmesan, red_pepper_flakes, oregano, garlic_butter)",
            parameters={
                "type": "object",
                "properties": {
                    "finish_type": {
                        "type": "string",
                        "description": "Finish type",
                        "enum": list(FINISHES.keys()),
                    },
                },
                "required": ["finish_type"],
            },
            wait_file="/keyspressing.mp3",
        )
        def select_finish(args, raw_data):
            cp, order, gd = get_state(raw_data)
            if not cp:
                return chainable_result("No pizza started yet.")

            ft = args.get("finish_type")
            if ft not in FINISHES:
                return chainable_result(f"Options: {', '.join(FINISHES.keys())}")
            problem = choice_problem("finish", ft, FINISHES[ft]["name"], FINISH_WORDS, raw_data,
                                     "Parmesan dusting, red pepper flakes, oregano sprinkle, or garlic butter drizzle?")
            if problem:
                return problem

            if ft in cp["finishes"]:
                return chainable_result(f"Already have {FINISHES[ft]['name']} on this pizza!")

            cp["finishes"].append(ft)
            cp["price"] = calculate_pizza_price(cp)

            finish_name = FINISHES[ft]["name"]
            result = chainable_result(
                f"Added {finish_name}! Any other finishes, or shall I wrap up this pizza?"
            )
            save_state(result, cp, order, gd)

            z_index = 90 + len(cp["finishes"]) - 1
            emit(result,{
                "type": "layer_added",
                "pizza_index": cp.get("index", 0),
                "category": "finish",
                "asset_path": finish_asset(ft),
                "z_index": z_index,
                "label": finish_name,
                "pizza_price": cp["price"],
                **order_totals_payload(order),
            })
            return result

        # ── done_with_pizza ──────────────────────────────────────────────

        @self.tool(
            name="done_with_pizza",
            description="Finalize the current pizza and add it to the order",
            parameters={"type": "object", "properties": {}, "required": []},
            wait_file="/keyspressing.mp3",
        )
        def done_with_pizza(args, raw_data):
            logger.info(f"TOOL CALLED: done_with_pizza args={args}")
            cp, order, gd = get_state(raw_data)
            if not cp:
                return spoken_result("No pizza being built right now.")

            if not cp.get("crust"):
                cp["crust"] = {"type": "hand_tossed", "bake": "classic"}
            if not cp.get("sauce"):
                cp["sauce"] = {"type": "classic_red", "amount": "normal"}
            if not cp.get("cheese"):
                cp["cheese"] = {"type": "mozzarella", "amount": "normal"}

            cp["price"] = calculate_pizza_price(cp)
            cp["summary"] = pizza_summary(cp)
            order["pizzas"].append(cp)
            order["subtotal"], order["tax"], order["total"] = calculate_order_totals(order)

            pizza_index = cp.get("index", len(order["pizzas"]) - 1)
            layers = get_pizza_layers(cp)

            msg = (
                f"Pizza #{pizza_index + 1} looks great! "
                "Would you like another pizza, or shall we add some sides and drinks?"
            )
            if len(order["pizzas"]) == 0 and len(cp.get("toppings", [])) == 1:
                msg += " Want to try our Two Pizza Deal? Two large pizzas for $24.99!"
            result = spoken_result(msg)

            gd["current_pizza"] = None
            gd["order"] = order
            result.update_global_data(gd)

            emit(result, {
                "type": "pizza_completed",
                "pizza_index": pizza_index,
                "pizza": cp,
                "layers": layers,
                "summary": cp["summary"],
                **order_totals_payload(order),
            })
            result.swml_change_step("confirming_pizza")
            return result

        # ── cancel_pizza ─────────────────────────────────────────────────

        @self.tool(
            name="cancel_pizza",
            description="Cancel the current pizza being built",
            parameters={"type": "object", "properties": {}, "required": []},
            wait_file="/keyspressing.mp3",
            gates=[CANCEL_PIZZA_GATE],
        )
        def cancel_pizza(args, raw_data):
            cp, order, gd = get_state(raw_data)
            pizza_index = cp.get("index", 0) if cp else 0

            result = spoken_result(
                "No problem, pizza cancelled. Would you like to start a new one?"
            )
            gd["current_pizza"] = None
            gd["order"] = order
            result.update_global_data(gd)

            emit(result,{
                "type": "pizza_cancelled",
                "pizza_index": pizza_index,
                **order_totals_payload(order),
            })

            if order["pizzas"]:
                result.swml_change_step("confirming_pizza")
            else:
                result.swml_change_step("greeting")
            return result

        # ── confirm_pizza ────────────────────────────────────────────────

        @self.tool(
            name="confirm_pizza",
            description="Customer confirms the pizza looks good, move to sides/drinks",
            parameters={"type": "object", "properties": {}, "required": []},
            wait_file="/keyspressing.mp3",
        )
        def confirm_pizza(args, raw_data):
            cp, order, gd = get_state(raw_data)
            msg = (
                "Awesome! Would you like to add any sides or drinks? "
                "We have breadsticks, garlic knots, wings, salads, and drinks!"
            )
            if not order.get("sides"):
                msg += " How about some garlic knots or breadsticks on the side?"
            result = spoken_result(msg)
            save_state(result, cp, order, gd)
            emit(result, {
                "type": "pizza_confirmed",
                "order": order,
                **order_totals_payload(order),
            })
            result.swml_change_step("ordering_sides")
            return result

        # ── modify_pizza ─────────────────────────────────────────────────

        @self.tool(
            name="modify_pizza",
            description="Go back to modify the last completed pizza",
            parameters={"type": "object", "properties": {}, "required": []},
            wait_file="/keyspressing.mp3",
        )
        def modify_pizza(args, raw_data):
            cp, order, gd = get_state(raw_data)
            if not order["pizzas"]:
                return spoken_result("No pizza to modify.")

            # Pop last pizza back into current_pizza
            pizza_index = cp.get("index", len(order["pizzas"]) - 1) if cp else len(order["pizzas"]) - 1
            cp = order["pizzas"].pop()
            order["subtotal"], order["tax"], order["total"] = calculate_order_totals(order)

            result = spoken_result(
                "OK, let's modify that pizza. What toppings would you like to add or remove? "
                "When you're done, say finished."
            )
            save_state(result, cp, order, gd)
            emit(result, {
                "type": "pizza_modify",
                "pizza_index": cp.get("index", pizza_index),
                **order_totals_payload(order),
            })
            result.swml_change_step("add_toppings")
            return result

        # ── change_pizza_size ─────────────────────────────────────────────

        @self.tool(
            name="change_pizza_size",
            description="Change the size of the last completed pizza without modifying anything else",
            parameters={
                "type": "object",
                "properties": {
                    "size": {
                        "type": "string",
                        "description": "New pizza size",
                        "enum": list(SIZES.keys()),
                    },
                },
                "required": ["size"],
            },
            wait_file="/keyspressing.mp3",
        )
        def change_pizza_size(args, raw_data):
            logger.info(f"TOOL CALLED: change_pizza_size args={args}")
            cp, order, gd = get_state(raw_data)
            if not order["pizzas"]:
                return spoken_result("No pizza to resize.")

            new_size = args.get("size")
            said = size_said(raw_data, 2)
            if new_size not in SIZES or said is None:
                return ask_aloud(SIZE_QUESTION)
            if said not in ("any", new_size):
                return ask_aloud(f"Just to check, did you want it {said}?")
            pizza = order["pizzas"][-1]
            pizza["size"] = new_size
            pizza["price"] = calculate_pizza_price(pizza)

            size_name = SIZES[new_size]["name"]
            result = spoken_result(
                f"Changed to {size_name}! Does that look good now?"
            )
            save_state(result, cp, order, gd)
            emit(result, {
                "type": "pizza_size_changed",
                "pizza_index": pizza.get("index", len(order["pizzas"]) - 1),
                "size": new_size,
                "size_name": size_name,
                "pizza": pizza,
                "summary": pizza_summary(pizza),
                **order_totals_payload(order),
            })
            return result

        # ── add_another_pizza ────────────────────────────────────────────

        @self.tool(
            name="add_another_pizza",
            description="Customer wants another pizza. Transitions to choose specialty or custom + size.",
            parameters={"type": "object", "properties": {}, "required": []},
            wait_file="/keyspressing.mp3",
        )
        def add_another_pizza(args, raw_data):
            cp, order, gd = get_state(raw_data)

            result = spoken_result(
                "Let's add another pizza! Would you like one of our specialties - "
                "Classic Pepperoni, Meat Lover's, Veggie Supreme, Hawaiian, or Margherita? "
                "Or would you like to build a custom one? And what size - small, medium, or large?"
            )
            save_state(result, cp, order, gd)
            emit(result, {
                "type": "adding_pizza",
                **order_totals_payload(order),
            })
            result.swml_change_step("greeting")
            return result

        # ── order_sides_only ─────────────────────────────────────────────

        @self.tool(
            name="order_sides_only",
            description="Customer wants to order only sides and drinks, no pizza",
            parameters={"type": "object", "properties": {}, "required": []},
            wait_file="/keyspressing.mp3",
        )
        def order_sides_only(args, raw_data):
            logger.info(f"TOOL CALLED: order_sides_only")
            cp, order, gd = get_state(raw_data)
            result = spoken_result(
                "No problem! What sides or drinks can I get you? "
                "We have breadsticks, garlic knots, wings, salads, and drinks!"
            )
            save_state(result, cp, order, gd)
            emit(result, {
                "type": "sides_only",
                **order_totals_payload(order),
            })
            result.swml_change_step("ordering_sides")
            return result

        # ── add_side ─────────────────────────────────────────────────────

        @self.tool(
            name="add_side",
            description="Add a side item to the order",
            parameters={
                "type": "object",
                "properties": {
                    "item": {
                        "type": "string",
                        "description": "Side item",
                        "enum": list(SIDES.keys()),
                    },
                    "quantity": {
                        "type": "integer",
                        "description": "How many",
                        "minimum": 1,
                        "maximum": 10,
                    },
                },
                "required": ["item"],
            },
            wait_file="/keyspressing.mp3",
        )
        def add_side(args, raw_data):
            cp, order, gd = get_state(raw_data)
            item_key = args.get("item")
            qty = args.get("quantity", 1)

            if item_key not in SIDES:
                return chainable_result(f"We don't have that. Options: {', '.join(SIDES.keys())}")
            problem = item_problem("side", item_key, SIDES[item_key]["name"], SIDE_WORDS, raw_data)
            if problem:
                return problem

            side_info = SIDES[item_key]

            # Check if already in order
            for s in order["sides"]:
                if s["key"] == item_key:
                    s["quantity"] += qty
                    break
            else:
                order["sides"].append({
                    "key": item_key,
                    "name": side_info["name"],
                    "price": side_info["price"],
                    "quantity": qty,
                })

            msg = f"Added {qty}x {side_info['name']}! Anything else?"
            if not order.get("drinks"):
                msg += " Want a drink to go with that?"
            result = chainable_result(msg)
            save_state(result, cp, order, gd)

            emit(result,{
                "type": "side_added",
                "item": item_key,
                "name": side_info["name"],
                "price": side_info["price"],
                "quantity": qty,
                "sides": order["sides"],
                **order_totals_payload(order),
            })
            back_to_ordering(result, gd)
            return result

        # ── remove_side ──────────────────────────────────────────────────

        @self.tool(
            name="remove_side",
            description="Remove a side item from the order",
            parameters={
                "type": "object",
                "properties": {
                    "item": {
                        "type": "string",
                        "description": "Side to remove",
                        "enum": list(SIDES.keys()),
                    },
                },
                "required": ["item"],
            },
            wait_file="/keyspressing.mp3",
        )
        def remove_side(args, raw_data):
            cp, order, gd = get_state(raw_data)
            item_key = args["item"]
            original_len = len(order["sides"])
            order["sides"] = [s for s in order["sides"] if s["key"] != item_key]

            if len(order["sides"]) == original_len:
                return chainable_result("That item isn't in your order.")

            result = chainable_result(f"Removed {SIDES.get(item_key, {}).get('name', item_key)}.")
            save_state(result, cp, order, gd)

            emit(result,{
                "type": "side_removed",
                "item": item_key,
                "sides": order["sides"],
                **order_totals_payload(order),
            })
            return result

        # ── add_drink ────────────────────────────────────────────────────

        @self.tool(
            name="add_drink",
            description="Add a drink to the order",
            parameters={
                "type": "object",
                "properties": {
                    "item": {
                        "type": "string",
                        "description": "Drink item",
                        "enum": list(DRINKS.keys()),
                    },
                    "quantity": {
                        "type": "integer",
                        "description": "How many",
                        "minimum": 1,
                        "maximum": 10,
                    },
                },
                "required": ["item"],
            },
            wait_file="/keyspressing.mp3",
        )
        def add_drink(args, raw_data):
            cp, order, gd = get_state(raw_data)
            item_key = args.get("item")
            qty = args.get("quantity", 1)

            if item_key not in DRINKS:
                return chainable_result(f"We don't have that. Options: {', '.join(DRINKS.keys())}")
            problem = item_problem("drink", item_key, DRINKS[item_key]["name"], DRINK_WORDS, raw_data)
            if problem:
                return problem

            drink_info = DRINKS[item_key]

            for d in order["drinks"]:
                if d["key"] == item_key:
                    d["quantity"] += qty
                    break
            else:
                order["drinks"].append({
                    "key": item_key,
                    "name": drink_info["name"],
                    "price": drink_info["price"],
                    "quantity": qty,
                })

            result = chainable_result(f"Added {qty}x {drink_info['name']}! Anything else?")
            save_state(result, cp, order, gd)

            emit(result,{
                "type": "drink_added",
                "item": item_key,
                "name": drink_info["name"],
                "price": drink_info["price"],
                "quantity": qty,
                "drinks": order["drinks"],
                **order_totals_payload(order),
            })
            back_to_ordering(result, gd)
            return result

        # ── remove_drink ─────────────────────────────────────────────────

        @self.tool(
            name="remove_drink",
            description="Remove a drink from the order",
            parameters={
                "type": "object",
                "properties": {
                    "item": {
                        "type": "string",
                        "description": "Drink to remove",
                        "enum": list(DRINKS.keys()),
                    },
                },
                "required": ["item"],
            },
            wait_file="/keyspressing.mp3",
        )
        def remove_drink(args, raw_data):
            cp, order, gd = get_state(raw_data)
            item_key = args["item"]
            original_len = len(order["drinks"])
            order["drinks"] = [d for d in order["drinks"] if d["key"] != item_key]

            if len(order["drinks"]) == original_len:
                return chainable_result("That drink isn't in your order.")

            result = chainable_result(f"Removed {DRINKS.get(item_key, {}).get('name', item_key)}.")
            save_state(result, cp, order, gd)

            emit(result,{
                "type": "drink_removed",
                "item": item_key,
                "drinks": order["drinks"],
                **order_totals_payload(order),
            })
            return result

        # ── review_order ─────────────────────────────────────────────────

        @self.tool(
            name="review_order",
            description="Send the full order summary to the customer's screen",
            parameters={"type": "object", "properties": {}, "required": []},
            wait_file="/keyspressing.mp3",
        )
        def review_order(args, raw_data):
            cp, order, gd = get_state(raw_data)
            order["subtotal"], order["tax"], order["total"] = calculate_order_totals(order)

            result = spoken_result(
                "Your full order is on the screen. Take a look and let me know if everything's good!"
            )
            save_state(result, cp, order, gd)

            emit(result,{
                "type": "order_reviewed",
                "order": order,
                **order_totals_payload(order),
            })
            return result

        # ── finalize_order ───────────────────────────────────────────────

        @self.tool(
            name="finalize_order",
            description="Lock the order and read the total before it is placed",
            parameters={"type": "object", "properties": {}, "required": []},
            wait_file="/keyspressing.mp3",
            gates=[DONE_ORDERING_GATE],
        )
        def finalize_order(args, raw_data):
            cp, order, gd = get_state(raw_data)

            if not order["pizzas"] and not order["sides"] and not order["drinks"]:
                return spoken_result("Your order is empty! Let's add something first.")

            order["subtotal"], order["tax"], order["total"] = calculate_order_totals(order)

            result = spoken_result(
                f"Your order total is ${order['total']:.2f}. Ready to place the order?"
            )
            gd["awaiting_payment"] = True
            save_state(result, cp, order, gd)

            emit(result,{
                "type": "order_finalized",
                "order": order,
                **order_totals_payload(order),
            })
            result.swml_change_step("payment")
            return result

        # ── process_payment ──────────────────────────────────────────────

        @self.tool(
            name="process_payment",
            description="Place the order and get its order number. Payment is in demo mode: no card is taken.",
            parameters={"type": "object", "properties": {}, "required": []},
            wait_file="/keyspressing.mp3",
            gates=[PLACE_ORDER_GATE],
        )
        def process_payment(args, raw_data):
            cp, order, gd = get_state(raw_data)

            order_number = random.randint(100, 999)
            order["order_number"] = order_number

            goodbye = (f"Your order number is {order_number}. Your pizza will be ready shortly. "
                       "Thank you for ordering from Gino's Pizza!")
            # say() is an action, so the whole goodbye plays before hangup()
            # runs, with no wait for the model to write a reply first.
            result = SwaigFunctionResult(
                tool_result=f"Order {order_number} placed. The goodbye is playing and the call will end.",
                tool_prompt="Say nothing more.")
            save_state(result, cp, order, gd)

            emit(result,{
                "type": "payment_started",
                "order_number": order_number,
                **order_totals_payload(order),
            })
            result.say(goodbye).hangup()
            return result

        # ── cancel_order ─────────────────────────────────────────────────

        @self.tool(
            name="cancel_order",
            description="Cancel the entire order and start fresh",
            parameters={"type": "object", "properties": {}, "required": []},
            wait_file="/keyspressing.mp3",
            gates=[CANCEL_ORDER_GATE],
        )
        def cancel_order(args, raw_data):
            gd = (raw_data or {}).get("global_data", {})
            fresh_order = new_order()

            result = spoken_result("Order cancelled. Would you like to start a new one?")
            gd["current_pizza"] = None
            gd["order"] = fresh_order
            result.update_global_data(gd)

            emit(result,{
                "type": "order_cancelled",
                **order_totals_payload(fresh_order),
            })
            result.swml_change_step("greeting")
            return result

    def on_summary(self, summary=None, raw_data=None):
        if summary:
            logger.info(f"Call summary: {summary}")
        if raw_data:
            calls_dir = Path(__file__).parent / "calls"
            calls_dir.mkdir(exist_ok=True)
            call_id = raw_data.get("call_id", "unknown")
            out_path = calls_dir / f"{call_id}.json"
            try:
                out_path.write_text(json.dumps(raw_data, indent=2, default=str))
                logger.info(f"Saved call data to {out_path}")
            except Exception as e:
                logger.error(f"Failed to save call data: {e}")


# ═════════════════════════════════════════════════════════════════════════════
# Server Setup
# ═════════════════════════════════════════════════════════════════════════════

def create_server():
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", 5000))

    server = AgentServer(host=host, port=port)
    server.register(GinosPizzaAgent(), "/swml")

    # Health check
    @server.app.get("/health")
    def health_check():
        return {"status": "healthy", "agent": "ginospizza"}

    @server.app.get("/ready")
    def ready_check():
        if swml_handler_info.get("address"):
            return {"status": "ready", "address": swml_handler_info["address"]}
        return {"status": "initializing"}

    # Token endpoint
    @server.app.get("/get_token")
    def get_token():
        # Handler registration may have been skipped/failed at startup (e.g. proxy
        # URL not yet set). Lazily retry once, serialized so workers don't race.
        if not swml_handler_info.get("address_id"):
            with _swml_setup_lock:
                if not swml_handler_info.get("address_id"):
                    setup_swml_handler()

        if not swml_handler_info.get("address_id"):
            return JSONResponse(
                {"error": f"SWML handler not registered: {swml_setup_error or 'check startup logs'}"},
                status_code=500,
            )

        client = build_rest_client()
        if client is None:
            return JSONResponse({"error": "SignalWire credentials not configured"}, status_code=500)

        try:
            expire_at = int(time.time()) + 3600 * 24
            guest = client.fabric.tokens.create_guest_token(
                allowed_addresses=[swml_handler_info["address_id"]],
                expire_at=expire_at,
            )
            return {"token": guest.get("token", ""), "address": swml_handler_info["address"]}
        except Exception as e:
            logger.error(f"Token request failed: {e}")
            return JSONResponse({"error": str(e)}, status_code=500)

    # Menu API
    @server.app.get("/api/menu")
    async def get_menu():
        return {"menu": get_full_menu()}

    # Serve web frontend (assets are inside web/assets/)
    web_dir = Path(__file__).parent / "web"
    if web_dir.exists():
        server.serve_static_files(str(web_dir))

    # Setup SWML handler
    setup_swml_handler()

    return server


server = create_server()
app = server.app

if __name__ == "__main__":
    server.run()
