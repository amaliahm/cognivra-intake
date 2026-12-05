build a small intake service for supplier invoices that:
1-receives raw invoice text from API endpoint
2-uses LLM to exract structured fields
3-validates the extraction fields
4-classify the received invoices to accepted and rejected ones and stores each one results in postgreSQL
5-starts the service with one command using docker compose

constraints: 
python: 3.15.2
fastAPI
database: postgreSQL 19.0
ORM: SQL alchemy and alembic
LLM: Baidu: ERNIE-5.5-Flash-Preview (free) from openROuter 

required fileds to extract: supplier name, invoice number, invoice date (iso format), currency (3 letter code), total (number), tax amount (bumber), line items which is list of {description, quantity, unit price, amount}

API: 
post /extract where body is "text": "raw invoice text here...."
expected respose: 
{ status: accepted, data: { ...(extracted fields)}, id: uuid} or {status: rejected, reason: ...(human readable reason), data: {....(the extracted fields)}, id: uuid}

validation rules: all required fields are present and non empty, invoice date is a valid date, sum(line_items.amount) + tax amount ~ total (allow small floating point tolerance as 0.01), if any rule does fail so the invoice will be stored as rejected with clear reason

storage: two tables where the first one is for extractions and the second one for line items, store both rejected and accepted results (for the rejected store also the reason), store the raw text also and the LLM cost

docker: docjer-compose.yaml that starts teh fastAPI app and postgreSQL, use one command (docker compose up --build), app should wait for postgreSQL to be ready, include simple health endpoint get /health

extraction (using LLM): write clear prompt that forces the model to retunr only valid JSON, handle cases where the model returns markdown or extra text, log prompt, response, cost (openRouter returns usage)

project structure (suggested one but u could modify it if needed): 
app/{main,extractor,models,databse,schemas..}.py
docker-compose.yml
Dockerfile
requirements.txt
README.md

notes: keep the code clean and easy to follow, add basic logging, is something is ambiguous so make reasonable decision and comment it or document it in a short README file
