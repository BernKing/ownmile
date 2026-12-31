.PHONY: demo test lint check clean

demo:
	python3 -m ownmile demo --port 18372

test:
	python3 -m unittest discover -s tests -t .

lint:
	ruff check .

check:
	python3 -m compileall -q ownmile tests tools
	python3 -m unittest discover -s tests -t .

clean:
	rm -rf build dist *.egg-info
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
