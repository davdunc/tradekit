# tradekit RS filter — Step Functions stack in the stockability account.
# Nothing here runs on its own: `make deploy` needs an SSO session and the operator's OK.
PROFILE ?= stockability
REGION  ?= us-east-2
STACK   ?= tradekit-rs-filter
ACCOUNT ?= $(shell aws --profile $(PROFILE) sts get-caller-identity --query Account --output text)
ARTIFACT_BUCKET ?= falcon-deploy-$(ACCOUNT)-$(REGION)
PANDAS_LAYER    ?= arn:aws:lambda:us-east-2:336392948345:layer:AWSSDKPandas-Python313:16
SLACK_SECRET    ?= falcon/slack
MASSIVE_SECRET  ?= falcon/massive
SCHEDULE ?= DISABLED
GROUPED_BUCKET ?= $(shell aws --profile $(PROFILE) --region $(REGION) cloudformation describe-stacks --stack-name falcon-actions --query "Stacks[0].Outputs[?OutputKey=='DistillBucketName'].OutputValue" --output text)
AWS = aws --profile $(PROFILE) --region $(REGION)

.PHONY: build test package deploy run-premarket run-eod latest clean

build:  ## handlers + the one shared module, nothing else
	rm -rf build && mkdir -p build
	cp src/handlers.py build/
	cp ../../src/tradekit/analysis/rs_filter.py build/rs_filter.py

test: build
	cd ../.. && .venv/bin/python -m pytest -q tests/test_rs_filter_infra.py

package: build
	@test -n "$(ARTIFACT_BUCKET)" || (echo "set ARTIFACT_BUCKET" && exit 1)
	$(AWS) cloudformation package --template-file template.yaml --s3-bucket $(ARTIFACT_BUCKET) \
	  --s3-prefix falcon-deploy/$(STACK) --output-template-file packaged.yaml

deploy: package
	@test -n "$(PANDAS_LAYER)" || (echo "set PANDAS_LAYER" && exit 1)
	@test -n "$(MASSIVE_SECRET)" || (echo "set MASSIVE_SECRET to the existing app's secret name" && exit 1)
	$(AWS) cloudformation deploy --stack-name $(STACK) --template-file packaged.yaml \
	  --capabilities CAPABILITY_IAM --parameter-overrides PandasLayerArn=$(PANDAS_LAYER) \
	  SlackSecretId=$(SLACK_SECRET) MassiveSecretId=$(MASSIVE_SECRET) GroupedBucket=$(GROUPED_BUCKET) ScheduleState=$(SCHEDULE)

run-premarket:
	$(AWS) stepfunctions start-execution --state-machine-arn $$($(AWS) cloudformation describe-stacks \
	  --stack-name $(STACK) --query "Stacks[0].Outputs[?OutputKey=='StateMachineArn'].OutputValue" --output text) \
	  --input '{"mode":"premarket","live":true,"sessions":60,"top":25}'

run-eod:
	$(AWS) stepfunctions start-execution --state-machine-arn $$($(AWS) cloudformation describe-stacks \
	  --stack-name $(STACK) --query "Stacks[0].Outputs[?OutputKey=='StateMachineArn'].OutputValue" --output text) \
	  --input '{"mode":"eod","sessions":60,"top":25}'

latest:
	$(AWS) s3 cp $$($(AWS) cloudformation describe-stacks --stack-name $(STACK) \
	  --query "Stacks[0].Outputs[?OutputKey=='LatestResult'].OutputValue" --output text) - | python3 -m json.tool

clean:
	rm -rf build packaged.yaml
