from src.contracts import RequestSpec
from src.llm import generate
def parse_request(text):
    prompt = f"""convert this request into JSON with exactly these keys:
topic (string), duration_minutes (integer),
output_format (must be exactly one of: "pptx", "docx", "pdf" - use "pptx" if not specified), audience (string),
teaching_instructions (string).
Preserve any explicit delivery or exercise directions in teaching_instructions, including instructions
about where to pose questions before showing the answers. Use an empty string if none were given.
Reply with ONLY the JSON - no other text.

Request: {text}"""
    return generate(prompt, RequestSpec, agent="parser")
