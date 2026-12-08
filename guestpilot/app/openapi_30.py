"""Convert the JSON Schema constructs emitted by GuestPilot's FastAPI models."""

from copy import deepcopy


NULL_ONLY = {"type": "string", "nullable": True, "enum": [None]}


def convert_openapi(document, public_url):
    result = deepcopy(document)
    result["openapi"] = "3.0.3"
    result.pop("jsonSchemaDialect", None)
    result["servers"] = [{"url": public_url}]
    components = document.get("components", {}).get("schemas", {})

    def convert_schema(source):
        if isinstance(source, bool):
            return {} if source else {"not": {}}

        schema = {}
        for key, value in source.items():
            if key == "properties":
                schema[key] = {name: convert_schema(child) for name, child in value.items()}
            elif key in {"items", "not"} or (key == "additionalProperties" and isinstance(value, dict)):
                schema[key] = convert_schema(value)
            elif key in {"allOf", "oneOf", "anyOf"}:
                schema[key] = [convert_schema(child) for child in value]
            elif key == "const":
                schema.setdefault("enum", [value])
            elif key == "enum" and "const" in source:
                schema[key] = [member for member in value if member == source["const"]]
            elif key in {"exclusiveMinimum", "exclusiveMaximum"}:
                bound = "minimum" if key == "exclusiveMinimum" else "maximum"
                inclusive = source.get(bound)
                if inclusive is None or (value >= inclusive if bound == "minimum" else value <= inclusive):
                    schema[bound] = value
                    schema[key] = True
            elif key in {"minimum", "maximum"}:
                schema.setdefault(key, value)
            elif key == "examples":
                if value and "example" not in source:
                    schema["example"] = value[0]
            elif key == "propertyNames":
                # OAS 3.0 has no map-key schema. Preserve it for consumers that
                # understand the extension and document it for everyone else.
                schema["x-propertyNames"] = value
                limits = []
                if "minLength" in value:
                    limits.append(f"at least {value['minLength']} character(s)")
                if "maxLength" in value:
                    limits.append(f"at most {value['maxLength']} characters")
                if limits:
                    description = source.get("description", "")
                    schema["description"] = (description + " Map keys must have " + " and ".join(limits) + ".").strip()
            elif key != "description" or "description" not in schema:
                schema[key] = value

        if isinstance(schema.get("type"), list):
            branches = [{"type": kind} for kind in schema.pop("type")]
            schema.setdefault("allOf", []).append(convert_schema({"anyOf": branches}))
        if schema.get("type") == "null":
            schema.update(NULL_ONLY)
        choices = schema.get("anyOf", [])
        if len(choices) == 2 and NULL_ONLY in choices:
            non_null = next((choice for choice in choices if choice != NULL_ONLY), NULL_ONLY)
            ref = non_null.get("$ref", "")
            if ref.startswith("#/components/schemas/"):
                name = ref.rsplit("/", 1)[-1].replace("~1", "/").replace("~0", "~")
                target = components[name]
                if isinstance(target, dict) and isinstance(target.get("type"), str):
                    non_null = convert_schema(target)
            if non_null.get("type") and not non_null.keys() & {"enum", "not", "anyOf", "oneOf", "allOf"}:
                del schema["anyOf"]
                schema = {**non_null, **schema, "nullable": True}
        if "$ref" in schema and len(schema) > 1:
            schema.setdefault("allOf", []).insert(0, {"$ref": schema.pop("$ref")})
        return schema

    def convert_schema_locations(node):
        if isinstance(node, list):
            return [convert_schema_locations(value) for value in node]
        if isinstance(node, dict):
            return {
                name: convert_schema(value) if name == "schema" else convert_schema_locations(value)
                for name, value in node.items()
            }
        return node

    result["paths"] = convert_schema_locations(result["paths"])
    if "components" in result:
        result["components"] = convert_schema_locations(result["components"])
        result["components"]["schemas"] = {
            name: convert_schema(schema) for name, schema in components.items()
        }
    return result
