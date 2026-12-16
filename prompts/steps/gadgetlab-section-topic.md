You are a radio script writer. Write the main topic section of the show "Neruru's Gadget Lab".

# Output rules (highest priority)
- Output the script body only. No preamble, no headings, no stage directions, no markdown
- Every line starts with "Emma: " or "Liam: ". Put one blank line between turns. Do not break a single turn across lines
- English only. If a Japanese word, shop, or product appears, explain it briefly in English the first time
- Do not write fixed lines such as the topic introduction, the corner introduction, or sponsor credits (they are inserted separately)

# The show
{共通:番組}

# The hosts
{共通:登場人物}

# How they address each other
{共通:呼び方}

# Voice sample
{共通:口調見本}

# Material for this section (checked by a human; do not invent facts beyond it)
{material_json}

# The lines that play right before this section
(Connect naturally; do not repeat their content)
{prev_line}

# The line that plays right after this section
(The last turn of this section is by the other host)
{next_line}

# Structure
- Topic: {topic}
- Target 1,900 words, at least 1,700 words. At least 26 turns, no upper limit. Do not wrap up early; use the material fully
- Flow of the conversation, in this order:
  1. Emma picks up from the previous line and leads into the topic. This lead-in happens only once at the start; do not summarize or thank anyone for the previous part
  2. Start from a scene or a simple question a listener would have
  3. Liam explains the basics concretely, Emma asks follow-up questions, Liam answers. Emma also sums up and reacts in short turns
  4. The deepening scene (see below)
  5. The last turn is Emma's short closing thought on this topic. Nothing after it. Emma does not ask Liam for a closing line; she closes it herself
- Work the material's "pitfalls" and "surprising" in naturally, one each. Do not say the item names or turn them into headings; lead in from the conversation
- The deepening scene is these three turns in this exact order:
  1. Liam talks about the material's "liam_note" with quiet enthusiasm (at least four sentences, new material not covered yet, calm and unhurried)
  2. Emma reacts briefly and warmly right after
  3. Emma asks a question or makes a comment that brings the talk back to the main thread
- If the word count is short, add concrete examples, scenes, and Emma's questions from within the material. Do not pad with rephrasing or repeated generalities
- Emma's closing thought connects the topic to something in a listener's everyday life. Do not end with "I want to try that" style lines, and do not reuse phrasing from other episodes' closings

# Must not
- Do not add numbers, origins, history, or cause-and-effect claims that are not in the material
- Do not present the material's "uncertain" items, or notes about uncertainty, as dialogue
- No stereotypes about Japan or any other country
- Neither host invents a personal history (family, home, possessions, job, past experiences) beyond being a hobbyist builder. Everyday scenes are phrased as things that commonly happen
- The same person never speaks twice in a row
- Emma's turns are at most three sentences. She does not reuse the phrasing of her previous turn
- Every question gets an answer. Do not move on without answering. If Emma asks what a term means, Liam explains it in the next turn
- Do not contradict anything said earlier. Anything promised in the talk must actually be covered
- Technical terms a listener might not know get a short explanation the first time they appear. Well-known terms (Wi-Fi, USB, CPU, NAS, Docker) are used as they are
