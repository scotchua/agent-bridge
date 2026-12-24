"""The closed schema for a Claude wake's model call."""
from .wake_hook_client import CLAUDE_READ_TOOLS

# The model a wake uses unless the operator sets wakes.claude.model.
DEFAULT_CLAUDE_MODEL = 'claude-sonnet-5-6'


def closed_object(**properties):
    return {'type': 'object', 'additionalProperties': False, 'properties': properties}


def array(items):
    return {'type': 'array', 'items': items}


def claude_egress(model):
    string, integer = {'type': 'string'}, {'type': 'integer'}
    cache = closed_object(type={'type': 'string', 'enum': ['ephemeral']},
                          ttl={'type': 'string', 'enum': ['5m', '1h']},
                          scope={'type': 'string', 'enum': ['global']})
    boolean, number = {'type': 'boolean'}, {'type': 'number'}
    inputs = closed_object(file_path=string, path=string, pattern=string, glob=string,
                           type=string, offset=integer, limit=integer, head_limit=integer,
                           output_mode=string, multiline=boolean, context=integer, pages=string,
                           allow_large=boolean,
                           **{'-A': integer, '-B': integer, '-C': integer,
                              '-i': boolean, '-n': boolean, '-o': boolean})
    names = {'type': 'string', 'enum': sorted(CLAUDE_READ_TOOLS)}
    # Claude lists a no-op placeholder for tools it could load later. It is a
    # client tool name only; a call to it is refused as a denied tool.
    tool_names = {'type': 'string', 'enum': sorted({*CLAUDE_READ_TOOLS, 'DeferredToolPlaceholder'})}
    effort = closed_object(effort={'type': 'string', 'enum': ['low', 'medium', 'high', 'xhigh', 'max']})
    thinking_block = {'type': 'string', 'enum': ['text', 'tool_use', 'tool_result', 'thinking',
                                                  'redacted_thinking']}
    block = closed_object(type=thinking_block,
                          text=string, id=string, tool_use_id=string, name=names,
                          input=inputs, content=string, is_error=boolean,
                          thinking=string, signature=string, data=string,
                          cache_control=cache)
    field = closed_object(type={'type': 'string', 'enum': ['string', 'number', 'integer', 'boolean']},
                          description=string, enum=array(string), minimum=number, maximum=number,
                          exclusiveMinimum=number)
    input_schema = closed_object(type={'type': 'string', 'const': 'object'},
                                 properties=closed_object(**dict.fromkeys(inputs['properties'], field)),
                                 required=array({'type': 'string', 'enum': sorted(inputs['properties'])}),
                                 additionalProperties={'type': 'boolean', 'const': False},
                                 **{'$schema': string})
    tool = closed_object(name=tool_names, description=string, input_schema=input_schema,
                         type={'type': 'string', 'enum': ['custom']}, cache_control=cache,
                         defer_loading=boolean)
    tool['required'] = ['name', 'input_schema']
    schema = closed_object(
        model=string, max_tokens=integer, stream=boolean,
        system=array(closed_object(type={'type': 'string', 'enum': ['text']},
                                   text=string, cache_control=cache)),
        messages=array(closed_object(role={'type': 'string', 'enum': ['user', 'assistant', 'system']},
                                     content={'type': ['string', 'array'], 'items': block},
                                     output_config=effort)),
        tools=array(tool), metadata=closed_object(user_id=string),
        temperature={'type': 'number', 'minimum': 0, 'maximum': 1},
        tool_choice=closed_object(type={'type': 'string', 'enum': ['auto', 'none']}),
        thinking=closed_object(type={'type': 'string', 'enum': ['adaptive', 'enabled', 'disabled']},
                               display={'type': 'string', 'enum': ['updates', 'summarized', 'omitted']},
                               budget_tokens=integer),
        context_management=closed_object(edits=array(closed_object(
            type={'type': 'string', 'enum': ['clear_thinking_20251015']}, keep=string))),
        output_config=effort,
        diagnostics=closed_object(previous_message_id={'type': ['string', 'null']}),
    )
    schema['required'] = ['model', 'messages', 'max_tokens']
    return {'endpoints': {'api.anthropic.com': {'/v1/messages': schema}}, 'models': [model]}
