"""One answer in a declared shape from the Anthropic API: the call every judge and examiner makes.

Until 2026-11-30 three callers (the benchmark judge, the memory examiner, the correction judge) each made this call
with an output limit of 400 or 800 tokens and read whatever text came back. The limit covers the model's thinking as
well as its answer, so a verdict on eighteen requirements stopped mid-string, the caller met text that would not
parse, and the failure was recorded as the thing being judged: a lesson's trial case was "refused", and the edit the
owner had approved came back to his list unchanged, every time he approved it. A cut-off answer is not an answer:
here the limit is generous, and an answer that still hits it is raised by name, never returned.
"""

ANSWER_TOKENS = 16000          # thinking and answer together; a verdict on some forty requirements needs about 1,500


class AnswerCutOff(RuntimeError):
    """The model stopped at the output limit: what it wrote is not the answer."""


def answer(client, model, system, prompt, schema, timeout=120.0):
    """(text, response) of one structured answer. Raises AnswerCutOff when the model ran into the limit."""
    response = client.with_options(timeout=timeout, max_retries=1).messages.create(
        model=model, max_tokens=ANSWER_TOKENS, system=system, messages=[{"role": "user", "content": prompt}],
        output_config={"format": {"type": "json_schema", "schema": schema}})
    if getattr(response, "stop_reason", None) == "max_tokens":
        raise AnswerCutOff(f"{model} stopped at the {ANSWER_TOKENS}-token output limit; its answer is incomplete")
    return "".join(block.text for block in response.content if getattr(block, "type", None) == "text"), response
