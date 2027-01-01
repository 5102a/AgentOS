"""Offline contract for a non-streaming decision passthrough. No transport."""
import json
import math

from exit_gate import require, unique


def decode(raw):
    require(isinstance(raw, bytes) and 0 < len(raw) <= 65536, "size")
    obj = json.loads(raw, object_pairs_hook=unique, parse_constant=invalid)
    require(type(obj) is dict, "object required")
    return obj


def invalid(_):
    raise ValueError("invalid number")


def map_request(path, raw, expected_model):
    """Return the original provider's relative path and unchanged request."""
    require(path in ("/v1/decisions", "/v1/systemone"), "path")
    body = decode(raw)
    require(body.keys() <= {"model", "state", "questions", "stream"}
            and body.get("stream", False) is False
            and type(expected_model) is str and expected_model.strip()
            and body.get("model") == expected_model, "request scope")
    require(type(body.get("state")) in (str, list), "state")
    questions = body.get("questions")
    require(type(questions) is dict and questions, "questions")
    for key, question in questions.items():
        require(key.strip() and type(question) is dict
                and question.get("type") in ("noul", "choice"), "question type")
        if question["type"] == "choice":
            options = question.get("criteria")
            require(type(options) is dict and options and all(k.strip() for k in options),
                    "choice options")
    return "/decisions", raw


def score(n):
    require(type(n) in (int, float) and 0 <= n <= 1, "invalid score")
    return n


def validate_reply(path, request, model, status, reply):
    """Validate the observed score and choice shapes. Never retry or select."""
    require(type(status) is int and status == 200, "unsettled request")
    doc = decode(reply)
    # Accept only the reviewed success shape. Refusals, errors and unknown
    # extensions take precedence even if a provider also supplied an answer.
    require(doc.keys() <= {"model", "answers", "id", "usage"}, "non-success envelope")
    if "id" in doc:
        require(type(doc["id"]) is str and doc["id"].strip(), "invalid response id")
    if "usage" in doc:
        usage = doc["usage"]
        require(type(usage) is dict
                and usage.keys() <= {"prompt_tokens", "completion_tokens", "total_tokens"}
                and all(type(v) is int and v >= 0 for v in usage.values()), "unknown usage")
    _, raw = map_request(path, request, model)
    questions = decode(raw)["questions"]
    answers = doc.get("answers")
    require(doc.get("model") == model and type(answers) is dict
            and answers.keys() == questions.keys(), "response mismatch")
    for key, question in questions.items():
        item = answers[key]
        require(type(item) is dict, "answer")
        if question["type"] == "noul":
            require(item.keys() <= {"type", "noul"} and item.get("type", "noul") == "noul",
                    "score type")
            score(item.get("noul"))
        else:
            probs = item.get("probabilities")
            winner = item.get("choice")
            require(item.keys() == {"type", "choice", "probabilities"}
                    and item.get("type") == "choice" and type(probs) is dict
                    and probs.keys() == question["criteria"].keys()
                    and type(winner) is str and winner in probs
                    and abs(math.fsum(map(score, probs.values())) - 1) <= 0.01
                    and all(probs[winner] > value for option, value in probs.items()
                            if option != winner), "ambiguous or invalid choice")
    return answers
