"""Пример базы знаний и кнопки быстрых вопросов (ice breakers).

Пример нужен проверяющим Meta и новым студиям: одной кнопкой в редакторе базы знаний можно вставить
вымышленную студию и сразу проверить, как отвечает бот. Студия потом заменяет текст своими данными.
"""

SAMPLE_KNOWLEDGE_BASE = """## Artist and studio
- Studio: Demo Tattoo Studio (sample data for testing). The artist is "the artist" or "our team".
- Address: 10 Example Street, London.
- Opening hours: Tuesday to Saturday, 11:00–19:00.
- Languages: English.

## Styles
- Does: fine line, blackwork, colour realism, small lettering.
- Does not do: tattoo removal, piercing, permanent make-up.
- Cover-ups: possible depending on the old tattoo; ask for a photo, size and placement and pass it to the team.
- Minimum size: about 5 cm.
- Clients must be 18 or older. Never ask for documents in the chat.

## Prices (in £, ranges only)
Always say the final price is set by the artist once they know the idea, size and placement.

| Work | Size | Price |
| --- | --- | --- |
| Small piece | up to 5 cm | £80–150 |
| Medium piece | 5–15 cm | £150–350 |
| Large piece | from 15 cm | £350–600 per session |

## Booking and deposit
- To book, collect: the idea, size, placement, style, references and dates that suit the client. Then call create_booking_request.
- A deposit secures the date. Its amount and payment are handled only by the team: never ask for card details.
- Dates are confirmed by the team, not by the assistant.

## Aftercare (general, not medical advice)
- The team gives written aftercare instructions after the session. For anything that looks like an infection or allergy, the client should see a doctor.

## FAQ
- Do you do walk-ins? Only when there is a free slot; it is best to book in advance.
- How long does a session take? From 1 hour for small pieces to a full day for large ones.
"""

# Кнопки, которые Instagram показывает при первом сообщении студии (не больше 4).
ICE_BREAKERS = [
    ("How much does a tattoo cost?", "IB_PRICE"),
    ("How do I book a session?", "IB_BOOK"),
    ("What styles do you work in?", "IB_STYLES"),
    ("Talk to a human", "IB_HUMAN"),
]
