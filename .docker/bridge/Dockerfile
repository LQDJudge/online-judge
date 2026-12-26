FROM python:3.12

WORKDIR /app

COPY online-judge/requirements.txt /app/

RUN pip install -r requirements.txt
RUN pip install mysqlclient
RUN pip install setuptools
RUN pip install django-storages[s3]

COPY online-judge /app

EXPOSE 9998 9999

CMD ["python3", "manage.py", "runbridged"]
