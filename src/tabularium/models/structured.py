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


def messages(agent, timeout):
    return agent.anthropic_client.with_options(timeout=timeout, max_retries=0).messages


def invoke(agent, route, role, system, prompt, schema, timeout):
    import json
    from tabularium.models import provider_routing as routing
    from tabularium.tools import search_routing as web
    kind, model = route['kind'], route['model']
    family, billing = kind.split('_')
    search = role == 'search'
    if search and kind in web.PROVIDERS:
        return web.PROVIDERS[kind](agent, prompt, model)
    if family == 'openai':
        from openai import OpenAI
        plan = billing == 'subscription'
        key = agent._chatgpt_plan.access_token() if plan else agent.OPENAI_API_KEY
        if not key:
            raise routing.Unavailable('Missing route credentials')
        client = OpenAI(api_key=key, timeout=timeout, max_retries=0)
        fmt = {'format':{'type':'json_schema', 'name':role, 'strict':True, 'schema':schema}} if schema else {}
        response, streamed, items, _ = agent._responses_call(client, model=model, instructions=system, input_items=[{'role':'user', 'content':prompt}], tools=[], plan_mode=plan, text_format=fmt)
        if any(getattr(part, 'type', '') == 'refusal' for item in (items or getattr(response, 'output', [])) for part in getattr(item, 'content', []) or []):
            raise routing.Declined('Request declined')
        if getattr(response, 'status', 'completed') != 'completed':
            raise AnswerCutOff('Incomplete response')
        text, usage = streamed or response.output_text, getattr(response, 'usage', None)
    elif billing == 'subscription':
        if schema:
            system += '\nReturn only valid JSON matching this schema: '+json.dumps(schema)
        transport = web.PROVIDERS[kind]
        text, usage = transport(agent, prompt, model, system=system, search=False, timeout=timeout)
    elif kind == 'anthropic_api':
        if schema:
            text, response = answer(agent.anthropic_client, model, system, prompt, schema, timeout=timeout)
        else:
            response = messages(agent, timeout).create(model=model, system=system, messages=[{'role':'user', 'content':prompt}], max_tokens=2500)
            text = ''.join(block.text for block in response.content if block.type == 'text')
        if routing.declined(getattr(response, 'stop_reason', None), ''):
            raise routing.Declined('Request declined')
        usage = getattr(response, 'usage', None)
    elif kind == 'gemini_api':
        from tabularium.models import gemini_api
        if not agent.GEMINI_API_KEY:
            raise routing.Unavailable('Missing route credentials')
        body = {'systemInstruction':{'parts':[{'text':system}]}, 'contents':[{'role':'user', 'parts':[{'text':prompt}]}]}
        if schema:
            body['generationConfig'] = {'responseMimeType':'application/json', 'responseJsonSchema':schema}
        if search:
            body['tools'] = [{'google_search':{}}]
        data = gemini_api.generate(agent, model, body, timeout)
        candidate = (data.get('candidates') or [{}])[0]
        if data.get('promptFeedback', {}).get('blockReason') or candidate.get('finishReason') in ('SAFETY', 'PROHIBITED_CONTENT', 'BLOCKLIST'):
            raise routing.Declined('Request declined')
        if candidate.get('finishReason', 'STOP') != 'STOP':
            raise AnswerCutOff('Incomplete response')
        text = ''.join(part.get('text', '') for part in candidate.get('content', {}).get('parts', []) if not part.get('thought'))
        if search:
            links = [chunk['web']['uri'] for chunk in candidate.get('groundingMetadata', {}).get('groundingChunks', []) if chunk.get('web', {}).get('uri')]
            if not links:
                raise web.NoEvidence('No search evidence')
            text += '\n'+'\n'.join(links)
        usage = data.get('usageMetadata')
    else:
        raise routing.Unavailable('Unsupported route')
    try:
        agent._inbox.record_event('response', model, billing, family, usage, role=role)
    except Exception:
        pass
    return text
