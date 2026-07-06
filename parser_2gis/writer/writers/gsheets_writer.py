"""Google Sheets writer — writes parsed records directly to Google Sheets.

Writes in batches (every N records) so data is never lost if the parser crashes.
Uses a service account JSON file for authentication.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, Callable

from pydantic import ValidationError

from ...common import report_from_validation_error
from ...logger import logger
from ..models import CatalogItem
from .file_writer import FileWriter

if TYPE_CHECKING:
    from ..options import WriterOptions


class GoogleSheetsWriter(FileWriter):
    """Writer that pushes parsed data to Google Sheets in batches.

    Args:
        sheet_key: Google Sheets spreadsheet key (from the URL).
        writer_options: Writer options.
        credentials_path: Path to the service account JSON file.
        batch_size: How many records to accumulate before writing.
    """

    # We won't use _file_path / _file from FileWriter
    def __init__(self, sheet_key: str, writer_options: WriterOptions,
                 credentials_path: str | None = None,
                 batch_size: int = 50) -> None:
        self._sheet_key = sheet_key
        self._options = writer_options
        self._batch_size = batch_size

        # Buffer of rows to write
        self._buffer: list[list[Any]] = []
        self._wrote_count = 0

        # Lazy-import gspread (optional dependency)
        try:
            import gspread
            from google.oauth2.service_account import Credentials
        except ImportError:
            raise ImportError(
                'Для Google Sheets требуется установить: pip install gspread google-auth'
            )

        scopes = ['https://www.googleapis.com/auth/spreadsheets']
        if credentials_path:
            creds = Credentials.from_service_account_file(credentials_path, scopes=scopes)
        else:
            # Default: try the path in config via env var
            import os
            env_path = os.environ.get('PARSER_2GIS_GOOGLE_CREDENTIALS')
            if env_path:
                creds = Credentials.from_service_account_file(env_path, scopes=scopes)
            else:
                raise ValueError(
                    'Укажите путь к service account JSON через --gsheets-credentials '
                    'или переменную PARSER_2GIS_GOOGLE_CREDENTIALS'
                )

        self._gc = gspread.authorize(creds)
        self._sheet = self._gc.open_by_key(sheet_key).sheet1

        self._init_columns()

    def _init_columns(self) -> None:
        """Define column mapping (same as CSVWriter's _data_mapping)."""
        self._type_names: dict[str, str] = {
            'parking': 'Парковка',
            'street': 'Улица',
            'road': 'Дорога',
            'crossroad': 'Перекрёсток',
            'station': 'Остановка',
        }

        self._complex_mapping: dict[str, Any] = {
            'phone': 'Телефон', 'email': 'E-mail', 'website': 'Веб-сайт', 'instagram': 'Instagram',
            'twitter': 'Twitter', 'facebook': 'Facebook', 'vkontakte': 'ВКонтакте', 'whatsapp': 'WhatsApp',
            'viber': 'Viber', 'telegram': 'Telegram', 'youtube': 'YouTube', 'skype': 'Skype',
        }

        data_mapping: dict[str, Any] = {
            'name': 'Наименование', 'description': 'Описание', 'rubrics': 'Рубрики',
            'address': 'Адрес', 'address_comment': 'Комментарий к адресу',
            'postcode': 'Почтовый индекс', 'living_area': 'Микрорайон', 'district': 'Район', 'city': 'Город',
            'district_area': 'Округ', 'region': 'Регион', 'country': 'Страна', 'schedule': 'Часы работы',
            'timezone': 'Часовой пояс', 'general_rating': 'Рейтинг', 'general_review_count': 'Количество отзывов',
        }

        for k, v in self._complex_mapping.items():
            for n in range(1, 4):  # columns_per_entity = 3
                data_mapping[f'{k}_{n}'] = f'{v} {n}'

        data_mapping.update({
            'point_lat': 'Широта',
            'point_lon': 'Долгота',
            'url': '2GIS URL',
            'type': 'Тип',
        })

        self._data_mapping: dict[str, str] = data_mapping
        self._header = list(self._data_mapping.keys())

    @property
    def _data_mapping_keys(self) -> list[str]:
        return self._header

    def _append_contact(self, data: dict[str, Any], contact_group: Any,
                         contact_type: str, priority_fields: list[str],
                         formatter: Callable[[str], str] | None = None) -> None:
        """Extract a contact and write it into the data row."""
        contacts = [x for x in contact_group.contacts if x.type == contact_type]
        for i, contact in enumerate(contacts, 1):
            contact_value = None
            for field in priority_fields:
                if hasattr(contact, field):
                    contact_value = getattr(contact, field)
                    break

            if not contact_value:
                return

            data_name = f'{contact_type}_{i}'
            if data_name in data:
                data[data_name] = formatter(contact_value) if formatter else contact_value
                if self._options.csv.add_comments and contact.comment:
                    data[data_name] += ' (%s)' % contact.comment

    def write(self, catalog_doc: Any) -> None:
        """Parse one catalog item and buffer it for batch write."""
        if not self._check_catalog_doc(catalog_doc):
            return

        item = catalog_doc['result']['items'][0]
        try:
            catalog_item = CatalogItem(**item)
        except ValidationError as e:
            errors = report_from_validation_error(e, item)
            error_str = 'Ошибка парсинга для Google Sheets: ' + str(errors)
            logger.error(error_str)
            return

        row_data: dict[str, Any] = {k: None for k in self._header}

        # Name, description
        if catalog_item.name_ex:
            row_data['name'] = catalog_item.name_ex.primary
            row_data['description'] = catalog_item.name_ex.extension
        elif catalog_item.name:
            row_data['name'] = catalog_item.name
        elif catalog_item.type in self._type_names:
            row_data['name'] = self._type_names[catalog_item.type]

        row_data['type'] = catalog_item.type
        row_data['address'] = catalog_item.address_name

        if catalog_item.reviews:
            row_data['general_rating'] = catalog_item.reviews.general_rating
            row_data['general_review_count'] = catalog_item.reviews.general_review_count

        if catalog_item.point:
            row_data['point_lat'] = catalog_item.point.lat
            row_data['point_lon'] = catalog_item.point.lon

        row_data['address_comment'] = catalog_item.address_comment

        if catalog_item.address:
            row_data['postcode'] = catalog_item.address.postcode

        if catalog_item.timezone is not None:
            row_data['timezone'] = catalog_item.timezone

        for div in catalog_item.adm_div:
            for t in ('country', 'region', 'district_area', 'city', 'district', 'living_area'):
                if div.type == t:
                    row_data[t] = div.name

        row_data['url'] = catalog_item.url

        # Contacts
        for contact_group in catalog_item.contact_groups:
            for t in ['website', 'vkontakte', 'whatsapp', 'viber', 'telegram',
                      'instagram', 'facebook', 'twitter', 'youtube', 'skype']:
                self._append_contact(row_data, contact_group, t, ['url'])

            for field in row_data:
                if field.startswith('whatsapp') and row_data[field]:
                    row_data[field] = row_data[field].split('?')[0]

            for t in ['email', 'skype']:
                self._append_contact(row_data, contact_group, t, ['value'])

            self._append_contact(row_data, contact_group, 'phone', ['text', 'value'],
                                 formatter=lambda x: re.sub(r'^\+7', '8', re.sub(r'[^0-9+]', '', x)))

        # Schedule
        if catalog_item.schedule:
            row_data['schedule'] = catalog_item.schedule.to_str(
                self._options.csv.join_char,
                self._options.csv.add_comments,
            )

        row_data['rubrics'] = self._options.csv.join_char.join(
            x.name for x in catalog_item.rubrics
        )

        # Convert to flat list (order = _header)
        row = []
        for key in self._header:
            val = row_data[key]
            if val is None:
                row.append('')
            else:
                row.append(str(val))

        self._buffer.append(row)
        self._wrote_count += 1

        if self._options.verbose:
            logger.info('Парсинг [%d] > %s', self._wrote_count, row_data.get('name', '...'))

        # Flush buffer when it reaches batch size
        if len(self._buffer) >= self._batch_size:
            self._flush()

    def _flush(self) -> None:
        """Write buffered rows to Google Sheets."""
        if not self._buffer:
            return
        try:
            self._sheet.append_rows(self._buffer, value_input_option='USER_ENTERED')
            logger.info('Записано %d строк в Google Sheets (всего: %d)', len(self._buffer), self._wrote_count)
            self._buffer = []
        except Exception as e:
            logger.error('Ошибка записи в Google Sheets: %s', e)

    def __enter__(self) -> GoogleSheetsWriter:
        # Initialize header row on first call
        existing = self._sheet.get_all_values()
        if not existing or existing[0] != list(self._data_mapping.values()):
            # Clear sheet and write header
            self._sheet.clear()
            self._sheet.append_row(list(self._data_mapping.values()))
            logger.info('Создана новая таблица с заголовком (%d колонок)', len(self._data_mapping))
        else:
            logger.info('Таблица уже существует, продолжаем запись.')
            # Count existing rows to continue numbering
            self._wrote_count = len(existing) - 1  # minus header

        return self

    def __exit__(self, *exc_info) -> None:
        # Flush remaining buffer
        self._flush()

    def _open_file(self, file_path: str, mode: str = 'r'):
        raise NotImplementedError('GoogleSheetsWriter does not use file I/O')
