.PHONY: setup run test test-youtube clean-data clean

setup:
	./scripts/setup.sh

run:
	./run.sh

test:
	python3 -m unittest discover -s tests -v

test-youtube:
	TINYASR_TEST_YOUTUBE=1 python3 -m unittest discover -s tests -v

# Remove saved transcripts, stored media and temp uploads (keeps models and build output).
clean-data:
	rm -rf data/library.db data/library.db-* data/media data/tmp
	mkdir -p data

# Also remove downloaded models, build output, virtualenv and vendor clone.
clean: clean-data
	rm -rf models/*.tzf models/*.onnx models/*.tpar models/*.bin models/*.gz vendor .venv temp
