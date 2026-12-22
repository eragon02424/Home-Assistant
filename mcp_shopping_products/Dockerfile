ARG BUILD_FROM
FROM $BUILD_FROM

COPY requirements.txt /tmp/
RUN pip3 install --break-system-packages -r /tmp/requirements.txt

COPY run.sh /run.sh
COPY server.py /server.py
COPY recipes_ui.py /recipes_ui.py
COPY onedrive_client.py /onedrive_client.py
COPY grocy_tags.py /grocy_tags.py
COPY grocy_electronics.py /grocy_electronics.py
COPY shopping_amount.py /shopping_amount.py
COPY main.py /main.py
COPY static /static

RUN chmod +x /run.sh

CMD ["/run.sh"]
