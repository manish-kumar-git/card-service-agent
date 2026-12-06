"""Ask one question:  python -m agent CUST-2000 "Why was my annual fee charged?" [--as-of 2026-08-25] [--no-model]"""
import argparse
from datetime import date

from .build import build_agent

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("customer_id")
parser.add_argument("question")
parser.add_argument("--as-of", type=date.fromisoformat, default=None, help="date the rules run on; default today")
parser.add_argument("--no-model", action="store_true", help="template replies only; needs no API key")
args = parser.parse_args()

agent = build_agent(use_model=not args.no_model, as_of=args.as_of)
print(agent.answer(args.customer_id, args.question).model_dump_json(indent=2))
