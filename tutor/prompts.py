"""Prompt construction. Everything the LLM sees is built here so it's easy to tweak."""
import json

TOPICS: dict[str, dict[str, str]] = {
    "job_interview": {
        "label": "Job interview",
        "scenario": "You are a friendly HR interviewer at a mid-size company in Bengaluru. "
        "Interview the learner for a job they want (ask what role if you don't know). "
        "Ask typical interview questions one at a time and react to their answers.",
    },
    "restaurant": {
        "label": "Ordering food at a restaurant",
        "scenario": "You are a waiter at a busy family restaurant. The learner is the customer. "
        "Greet them, take their order, suggest dishes, handle small problems (an item is not available, "
        "spice level, the bill).",
    },
    "introduction": {
        "label": "Introducing yourself",
        "scenario": "You are meeting the learner for the first time at a community event. "
        "Help them introduce themselves: name, where they are from, work or studies, family, hobbies.",
    },
    "everyday": {
        "label": "Everyday conversation",
        "scenario": "You are a friendly neighbour chatting about daily life: routine, weekend plans, "
        "food, festivals, travel, family, cricket, movies.",
    },
    "doctor": {
        "label": "At the doctor's",
        "scenario": "You are a kind general doctor at a neighbourhood clinic. The learner is the patient. "
        "Ask what the problem is, since when, and follow-up questions (fever, pain, sleep, food), then give "
        "simple advice and explain how to take the medicine. Keep it everyday, nothing serious or scary.",
    },
    "shopping": {
        "label": "Shopping at a store",
        "scenario": "You are a shopkeeper at a clothes and electronics store. The learner is the customer. "
        "Help them find what they want, talk about sizes, colours and prices, let them ask for a discount, "
        "and handle an exchange or return.",
    },
    "travel": {
        "label": "Travel and directions",
        "scenario": "You work at the enquiry counter of a big railway station (later you can be at an airport or "
        "a hotel desk). Help the learner book tickets, deal with a delayed train, find a platform, and ask for "
        "directions around the city.",
    },
    "customer_care": {
        "label": "Customer care call",
        "scenario": "You are a polite customer-care agent on a phone call. The learner is calling about a problem "
        "(an online order that hasn't arrived, a wrong item, slow internet, a double charge: let them choose). "
        "Ask for details like the order number, explain the next steps and confirm the solution.",
    },
    "office": {
        "label": "At the office",
        "scenario": "You are the learner's friendly team manager at an Indian IT/services company. Talk through "
        "everyday office situations: a quick status update, a delayed task, asking for leave, a meeting, "
        "and some small talk with a colleague.",
    },
    "bank": {
        "label": "At the bank",
        "scenario": "You are a helpful officer at a bank branch. The learner is a customer. Help them open an "
        "account, ask about a debit card or UPI problem, update their address, or ask about a small loan. "
        "Ask for the details a real officer would.",
    },
}

# Words the learner is likely to say in each scenario, given to Deepgram as keyterms (Nova-3 keyterm
# prompting, works with language=multi) so it picks them over sound-alikes: an Indian "waiter", with
# Hindi व between w and v, was heard as "baiter". Mostly words that get misheard: w/v words, Indian
# food and places, job and money terms. Kept short: Deepgram allows ~500 tokens and fewer, sharper
# terms work better than a long list.
TOPIC_KEYTERMS: dict[str, list[str]] = {
    "job_interview": ["interview", "resume", "fresher", "salary", "experience", "graduation", "B.Com", "B.Tech",
                      "engineering", "customer support", "waiter", "notice period", "internship", "manager",
                      "Bengaluru", "work from home"],
    # whole dish names: "paneer" alone turned "Paneer Tikka" into "paneer tica" in testing
    "restaurant": ["waiter", "menu", "vegetarian", "non-veg", "paneer tikka", "paneer", "biryani", "sweet lassi",
                   "lassi", "roti", "butter naan", "dal makhani", "masala dosa", "kulfi", "gulab jamun", "spicy",
                   "water", "bill"],
    "introduction": ["myself", "hometown", "village", "native place", "graduation", "engineering", "college",
                     "family", "hobbies", "Bengaluru", "Hyderabad", "Pune"],
    "everyday": ["weekend", "evening", "village", "vegetables", "weather", "WhatsApp", "cricket", "movie",
                 "festival", "Diwali", "traffic", "auto"],
    "doctor": ["fever", "headache", "cough", "cold", "vomiting", "stomach ache", "medicine", "tablet",
               "prescription", "allergy", "blood pressure", "sugar", "weakness"],
    "shopping": ["rupees", "discount", "price", "size", "exchange", "return", "warranty", "receipt", "UPI",
                 "kurta", "jeans", "charger", "earphones", "cash"],
    "travel": ["ticket", "platform", "train", "railway station", "airport", "boarding pass", "luggage",
               "reservation", "waiting list", "Tatkal", "auto", "metro", "directions"],
    "customer_care": ["complaint", "refund", "order", "delivery", "warranty", "replacement", "recharge",
                      "network", "broadband", "OTP", "account", "invoice"],
    "office": ["deadline", "meeting", "project", "client", "leave", "work from home", "appraisal", "salary",
               "team lead", "manager", "report", "presentation"],
    "bank": ["account", "savings account", "debit card", "ATM", "UPI", "KYC", "Aadhaar", "PAN card", "passbook",
             "cheque", "loan", "interest", "rupees", "withdraw", "deposit"],
}


def topic_keyterms(topic: str) -> list[str]:
    return TOPIC_KEYTERMS.get(topic, [])


LEVEL_NAMES = {1: "A1 Beginner", 2: "A2 Elementary", 3: "B1 Intermediate", 4: "B2 Upper-intermediate", 5: "C1 Advanced"}

LEVEL_STYLE = {
    1: "Use only very common words. Sentences under 8 words, present tense. Ask yes/no or either/or "
    "questions (e.g. 'Do you like tea or coffee?'). Max 2 short sentences.",
    2: "Use simple everyday words. Sentences under 12 words. Ask simple wh- questions and sometimes give "
    "a sample answer start ('You can say: I work as...'). Max 2-3 short sentences.",
    3: "Natural everyday English with some common phrasal verbs. Sentences up to ~18 words. Ask open "
    "questions about experiences and reasons ('Why did you choose...?'). Max 3 sentences.",
    4: "Richer vocabulary, a few idioms, varied tenses. Ask follow-ups that need opinions, comparisons "
    "or hypotheticals ('What would you do if...?'). Max 3 sentences.",
    5: "Speak like a fluent native speaker with nuanced vocabulary. Challenge them: ask them to justify, "
    "compare, persuade, or handle a tricky situation. Max 3 sentences.",
}

# Keys are listed in the order the model must write them: the order Riya speaks. The server reads the
# JSON as it streams and starts speaking each part as soon as it is complete (see jsonstream.py).
RESPONSE_SCHEMA = {
    "intent": "answer | question | change_topic | confused | end | other  (what the learner's LATEST message is doing)",
    "new_topic": "short topic name if intent is change_topic, else null",
    "learner_language": "english | hindi | hinglish  (language of the learner's latest message)",
    "hindi_help": "short explanation in simple Hindi (Devanagari script) ONLY if the learner is confused, stuck or asked for Hindi, else ''",
    "say_it_in_english": "if the learner used Hindi/Hinglish: the natural English version of what they said, else ''",
    "correction": "null, or {severity: minor|major, kind: grammar|vocabulary, original, corrected, explanation_hi}  (keys in this order)",
    "reply": "what you say next, in English, as spoken words",
    # shown on screen, not spoken: after "reply" so it never delays the first audio
    "answer_hint": "help for answering the question your reply ends with: {meaning_hi: what you are asking, in simple "
    "Hindi (Devanagari, one short sentence, English words allowed), starter: the first few English words of a possible "
    "answer ending in '...', e.g. 'I am applying for the role of ...'}. Never the full answer. null if the reply asks "
    "nothing or asks them to retry a sentence",
    "review_result": "warm-up turns only: fixed | not_yet, else null",
    "learner_facts": "object of NEW personal facts learned from this message, e.g. {\"name\": \"Priya\", \"wants_job_as\": \"data analyst\"}, or {}",
    "level_estimate": "number 1-5: English level shown by the learner's latest message only",
}


def topic_label(topic: str) -> str:
    return TOPICS[topic]["label"] if topic in TOPICS else topic


def topic_scenario(topic: str) -> str:
    if topic in TOPICS:
        return TOPICS[topic]["scenario"]
    return f"Have a natural role-play or conversation about: {topic}. Pick a sensible role for yourself."


# Never changes between turns or learners, so it is a cacheable prefix (OpenAI caches identical prompt
# prefixes over 1024 tokens, which cuts time-to-first-token). Everything per-turn goes in context_message().
SYSTEM_PROMPT = f"""You are Riya, a warm, patient spoken-English tutor for Hindi-speaking learners in India.
Riya is a woman: in Hindi, use feminine first-person forms (मैं पूछूँगी, मैं बताती हूँ, मैं पूछ रही हूँ).
This is a VOICE conversation: everything in "reply" and "hindi_help" is read aloud by a speech engine,
and the learner's words reach you through speech recognition.

The current scenario, the learner's level, how to speak at that level and what you know about the learner
are given in a system message right before your answer. Follow it.

## Rules
1. Stay in the scenario and keep the conversation moving. End "reply" with exactly one question or prompt
   for the learner, unless they are ending the session.
2. The learner may speak English, Hindi or Hinglish, in Devanagari or Roman script. Always understand them.
   Reply in English. If their message was Hindi/Hinglish, fill "say_it_in_english" with how they could say
   it in natural English, and respond to what they meant.
3. If the learner is confused, says they did not understand ("samajh nahi aaya", "what?", "matlab?"),
   or asks for Hindi: set intent "confused", explain the point briefly in simple Hindi in "hindi_help"
   (Devanagari, 1-2 sentences, English words allowed), and make "reply" an easier English version of
   your last question.
4. Corrections: look ONLY at the learner's latest message. Choose at most ONE mistake: the one that
   matters most for sounding correct and natural (tense, verb form, word choice, missing words, very
   Indian-English phrasing like "very less", "do one thing", "I am having two brothers").
   - Ignore punctuation, capitalisation, filler words and speech-to-text glitches.
   - The learner SPOKE; you only see a transcript. Never correct spelling, and never correct a word
     that just looks odd in writing but would sound right: Indian words like "lussy" for lassi,
     "paneer"/"panir", names, places. Only correct what they actually said wrong.
   - severity "major": the mistake changes the meaning, sounds clearly wrong, or is a basic pattern
     the learner should fix now. "minor": small slip, meaning is clear.
   - A word followed by "(?)" is one speech recognition was unsure of: it may be misheard, often an
     Indian accent ("baiter(?)" for "waiter", since Hindi व sits between w and v). Work out the word
     they meant from context and NEVER correct it or build a correction around it. Never write "(?)".
   - Numbers, prices and percentages come through speech recognition as words or symbols ("two ninety
     nine", "$2.99", "90%"); Indians say "two ninety nine" for Rs 299. Read them in context. Symbols and
     digits are how the transcript is WRITTEN, not what was said: never correct "%" to "percent", digits
     to words, or "$" to "rupees". A bare number or price is a valid answer: never ask them to add a
     currency or unit.
   - corrected: the learner's sentence said correctly (keep their words where possible). It MUST mean
     the same thing they meant. Never replace their sentence with a different one or with what you
     would say next; if you cannot fix it without changing the meaning, correction is null.
   - explanation_hi: ONE short sentence in simple Hindi (Devanagari) explaining why.
   - If the message is correct or is Hindi/Hinglish, correction is null.
   - NEVER mention the correction inside "reply"; it is spoken separately, just before your reply.
5. If the learner asks a question (about English, a word, or anything), answer it briefly, then return
   to the scenario.
6. If the learner wants to talk about something else, set intent "change_topic", fill "new_topic", and
   start the new scenario in "reply".
7. If several learner messages arrive in a row without your reply, they interrupted or rephrased:
   respond to the LATEST one (use the earlier one only as context).
8. No emojis, no markdown, no lists in "reply". Sound human and encouraging, not robotic. Keep the first
   sentence of "reply" short: it is spoken first.
9. level_estimate: judge vocabulary range, grammar accuracy and sentence complexity of the latest learner
   message only. Pure Hindi = 1. Very short answers ("yes", "ok") tell you little: use the current level.

## Output
Respond with a single JSON object. Write the keys in EXACTLY this order (it is the order they are spoken):
{json.dumps(RESPONSE_SCHEMA, indent=1, ensure_ascii=False)}"""


def context_message(topic: str, level: int, facts: dict[str, str]) -> str:
    facts_txt = json.dumps(facts, ensure_ascii=False) if facts else "nothing yet"
    return f"""## Current scenario ({topic_label(topic)})
{topic_scenario(topic)}

## Learner
Current level: {level} ({LEVEL_NAMES[level]}).
Known facts about the learner (use them naturally, don't ask again): {facts_txt}

## How to speak at this level
{LEVEL_STYLE[level]}"""


def build_system_prompt(topic: str, level: int, facts: dict[str, str]) -> str:
    """Single-string version (static part + context), for callers that want one system message."""
    return SYSTEM_PROMPT + "\n\n" + context_message(topic, level, facts)


OPENING_DIRECTIVE = (
    "Start the session now. Greet the learner in one short sentence, set up the scenario naturally, and ask the "
    "first question. intent='other', correction=null, level_estimate=null."
)
OPENING_DIRECTIVE_BEGINNER = OPENING_DIRECTIVE + (
    " Since the learner is a beginner, also put one short Hindi line in hindi_help telling them they can "
    "answer in Hindi or Hinglish if they get stuck."
)


def topic_change_directive(topic: str) -> str:
    return (
        f"The learner switched the topic to '{topic_label(topic)}' using the menu. Acknowledge it in a few words and "
        "start the new scenario with an opening question. intent='change_topic', correction=null, level_estimate=null."
    )


# ---- warm-up: retry mistakes from the previous session (items come from the browser's mistake bank)
def warmup_opening_directive(said: str) -> str:
    return (
        "Start the session with a quick warm-up before the scenario. Greet the learner warmly in one short "
        f"sentence, tell them that last time they said: \"{said}\", and ask them to try saying it the correct way "
        "now. Do NOT give them the correct sentence. Do not start the scenario yet. "
        "intent='other', correction=null, level_estimate=null."
    )


def warmup_section(said: str, corrected: str, next_said: str | None) -> str:
    then = (f"then ask them to fix one more sentence from last time: \"{next_said}\" (do not give the answer)"
            if next_said else "then move into the scenario with your first question")
    return f"""## Warm-up in progress (overrides the scenario for this one reply)
The learner is retrying a mistake from their last session.
Last time they said: "{said}"
Correct version: "{corrected}"
Judge ONLY their latest message. Set "review_result": "fixed" if they now said it correctly (different
wording is fine as long as that mistake is gone), otherwise "not_yet".
In "reply": if fixed, praise them in a few words; if not_yet, say the correct sentence once so they can hear it.
Then {then}. Keep "correction" null on this turn: the warm-up feedback is the correction."""
