"""McpAsService adapter: expose enabled actions as MCP tool definitions."""
from . import actions

def list_tools():
    tools=[]
    for action in actions.list_actions():
        if not action["enabled"]: continue
        tools.append({
          "name":"action_"+action["name"].replace(".","_").replace("-","_"),
          "description":action["description"] or f"Invoke action {action['name']}",
          "inputSchema":action["input_schema"],
          "annotations":{"readOnlyHint":action["handler"]=="echo","destructiveHint":False}
        })
    return tools

def call_tool(tool_name, arguments):
    for action in actions.list_actions():
        expected="action_"+action["name"].replace(".","_").replace("-","_")
        if expected==tool_name and action["enabled"]:
            return actions.invoke(action["id"],arguments or {})
    raise ValueError("Unknown or disabled MCP tool")
