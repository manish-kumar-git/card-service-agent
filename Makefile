test:
	.venv/bin/python -m pytest -q
gate:
	.venv/bin/python -m evals.run --offline --gate
eval:
	.venv/bin/python -m evals.run --gate
