.PHONY: build install logs deploy build-tw

# Build, install and show logs
deploy-apk: build-apk install logs

# rm -rf src/app/data/*
clean:
	rm -rf src/app/assets/*
	rm -rf src/app/data/*
	rm -rf src/app/index.html

# Clean bin directory and build APK
build-apk: clean-all build-tw  build-react
	rm -rf bin/*
	@echo "Building APK..."
	./remote-build

build-mac: clean-all build-tw build-react
	rm -rf build/*
	rm -rf dist/*
	@echo "Building for macOS..."
	python setup.py py2app clean --verbose
	
# Install APK to connected device
install:
	@echo "Installing APK..."
	adb -s emulator-5554 install bin/*.apk

# Show Python logs from device
logs:
	@echo "Showing Python logs (Ctrl+C to stop)..."
	adb -s emulator-5554 logcat | grep -i python

build-tw:
	cd plugin && tiddlywiki \
		++./src/ \
		+plugins/tiddlywiki/highlight \
		+themes/tiddlywiki/vanilla \
		+themes/tiddlywiki/snowwhite \
		--output ../src/app/data/ \
		--render "$$:/plugins/ykanchan/TWikiAppPlugin/save/empty-external-js" \
		"[[base-]addsuffix<version>addsuffix[.html]]" "text/plain" \
		--output ../src/app/assets/ \
		"--render" "$$:/core/templates/tiddlywiki5.js" \
        "[[tiddlywikicore-]addsuffix<version>addsuffix[.js]]" "text/plain"

build-react:
	cd react-app && npm run build

run-clean: clean-all build-tw build-react
	python src/main.py

run:
	python src/main.py

clean-all: clean clean-s3 clean-local-test

# Delete all objects from S3 bucket
clean-s3:
	@echo "Deleting all objects from S3 bucket tiddlywiki-pywebview..."
	aws s3 rm s3://tiddlywiki-pywebview --recursive --profile yashwinkanchan-dev

clean-local-test:
	rm -rf testwiki/s3tiddlers/*