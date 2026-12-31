import base64
import binascii
import io
import secrets
import subprocess
from collections import Counter

from PIL import Image, ImageOps, UnidentifiedImageError
from werkzeug.exceptions import BadRequest, ServiceUnavailable

from odoo import fields, http
from odoo.http import content_disposition, request
from odoo.tools import file_open, find_in_path


class PopcornYearReviewController(http.Controller):

    @http.route('/popcorn/year-review/get', type='json', auth='user', website=True, methods=['POST'])
    def get_year_review(self, replay=False):
        partner = request.env.user.partner_id.sudo()
        test_member = request.env['popcorn.year.review.test.member'].sudo().search([
            ('partner_id', '=', partner.id), ('review_id.slide_ids', '!=', False),
        ], order='review_id desc, id desc', limit=1)
        reviews = request.env['popcorn.year.review'].sudo()
        preview_review = test_member.review_id or reviews.search([
            ('preview_partner_ids', 'in', [partner.id]),
            ('slide_ids', '!=', False),
        ], limit=1)
        review = preview_review or reviews.search([
            ('show_from', '<=', fields.Datetime.now()),
            ('slide_ids', '!=', False),
        ], limit=1)
        if not review:
            return {'show': False, 'available': False}
        if not preview_review and replay is not True and review.year <= (partner.year_review_seen_year or 0):
            return {'show': False, 'available': True}
        stats = self._get_stats(partner, review)
        if test_member:
            test_member._apply_stats_overrides(stats)
        favorite_hosts = self._favorite_hosts(review, partner, stats)
        stats['top_host'] = favorite_hosts[0] if favorite_hosts else {}
        steps = review.slide_ids.filtered(lambda step: step.metric_key != 'top_host' or favorite_hosts)
        if not steps:
            return {'show': False, 'available': False}
        return {
            'show': True,
            'available': True,
            'year': review.year,
            'progress_review_id': review.id if not preview_review else False,
            'report_url': f'/popcorn/year-review/{review.id}/report' + ('?test_run=1' if preview_review else ''),
            'report_lang': request.env.lang,
            'csrf_token': request.csrf_token(),
            'steps': [
                self._serialize_step(
                    step, stats, is_opening=index == 0, is_closing=index == len(steps) - 1,
                )
                for index, step in enumerate(steps)
            ],
        }

    @http.route('/popcorn/year-review/opened', type='json', auth='user', website=True, methods=['POST'])
    def record_opened(self, review_id):
        if type(review_id) is not int or review_id < 1:
            return False
        partner = request.env.user.partner_id
        review = request.env['popcorn.year.review'].sudo().browse(review_id).exists()
        if not review or not review.show_from or review.show_from > fields.Datetime.now() or not review.slide_ids:
            return False
        if partner in review.preview_partner_ids or review.test_member_ids.filtered_domain([('partner_id', '=', partner.id)]):
            return False
        request.env['popcorn.year.review.progress']._record_progress(review, partner)
        return True

    @http.route('/popcorn/year-review/<int:review_id>/report', type='http', auth='user', methods=['POST'])
    def report(self, review_id, **form):
        self._set_report_language(form)
        values = self._report_values(review_id, form)
        html = request.env['ir.qweb']._render('popcorn.year_review_report_page', values)
        if not values['preview_run']:
            partner = request.env.user.partner_id.sudo()
            request.env['popcorn.year.review.progress']._record_progress(values['review'], partner, generated=True)
            if values['year'] > (partner.year_review_seen_year or 0):
                partner.year_review_seen_year = values['year']
        return request.make_response(str(html), headers=self._private_headers() + [
            ('Content-Type', 'text/html; charset=utf-8'),
        ])

    @http.route('/popcorn/year-review/<int:review_id>/download', type='http', auth='user', methods=['POST'])
    def download(self, review_id, **form):
        self._set_report_language(form)
        values = self._report_values(review_id, form)
        try:
            binary = find_in_path('wkhtmltoimage')
        except IOError as error:
            raise ServiceUnavailable('PNG export requires wkhtmltoimage on the Odoo server.') from error
        html = request.env['ir.qweb']._render('popcorn.year_review_report_page', dict(values, exporting=True))
        try:
            result = subprocess.run(
                [binary, '--quiet', '--format', 'png', '--width', '720', '--disable-javascript',
                 '--disable-local-file-access', '-', '-'],
                input=str(html).encode('utf-8'), capture_output=True, timeout=20, check=True,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise ServiceUnavailable('The report image could not be generated.') from error
        filename = f"popcorn-year-in-review-{values['year']}.png"
        if form.get('open_image') == '1' or values['in_wechat']:
            token = secrets.token_urlsafe(24)
            request.env['popcorn.year.review.export'].sudo().create({
                'token': token, 'filename': filename, 'image': base64.b64encode(result.stdout),
            })
            response = request.redirect(f'/popcorn/year-review/image/{token}/{filename}', code=303)
            response.headers['Cache-Control'] = 'private, no-store'
            return response
        return self._image_response(result.stdout, filename)

    @http.route('/popcorn/year-review/image/<string:token>/<string:filename>',
                type='http', auth='user', methods=['GET'])
    def export_image(self, token, filename):
        image = request.env['popcorn.year.review.export'].sudo().search([
            ('token', '=', token),
            ('filename', '=', filename),
            ('create_uid', '=', request.env.uid),
            ('create_date', '>=', fields.Datetime.subtract(fields.Datetime.now(), minutes=15)),
        ], limit=1)
        if not image:
            raise request.not_found()
        return self._image_response(base64.b64decode(image.image), image.filename, disposition='inline')

    def _set_report_language(self, form):
        lang = form.get('report_lang')
        if lang and lang in dict(request.env['res.lang'].get_installed()):
            request.update_context(lang=lang)

    def _image_response(self, data, filename, disposition='attachment'):
        return request.make_response(data, headers=self._private_headers() + [
            ('Content-Type', 'image/png'),
            ('Content-Disposition', content_disposition(filename, disposition)),
        ])

    def _private_headers(self):
        return [('Cache-Control', 'private, no-store'), ('X-Content-Type-Options', 'nosniff')]

    def _favorite_hosts(self, review, partner, stats):
        exception = request.env['popcorn.year.review.host.exception'].sudo().search([
            ('review_id', '=', review.id), ('partner_id', '=', partner.id),
        ], limit=1)
        excluded_ids = set(exception.host_ids.ids)
        return [host for host in stats['hosts']['items'] if host['id'] not in excluded_ids]

    def _member_report_data(self, review, partner, test_member=None):
        stats = self._get_stats(partner, review)
        if test_member:
            test_member._apply_stats_overrides(stats)
        line = test_member.type_line_id if test_member else False
        if not line:
            results = review._types_by_partner(review._registrations(partner, membership_only=True))
            line = results.get(partner.id) or request.env['popcorn.year.review.type.line']
        return {
            'line': line, 'member_name': partner.name,
            'clubs': stats['total_clubs']['value'], 'hours': stats['hours']['value'],
            'topic_count': int(test_member.topic_count) if test_member and test_member.topic_count
            else len(stats['topics']['items']), 'hosts': self._favorite_hosts(review, partner, stats)[:3],
            'topics': stats['topics']['items'][:3], 'badges': stats['badges']['items'],
            'percentage': line.percentage if line and review.percentages_calculated_at else None,
        }

    def _report_values(self, review_id, form):
        review = request.env['popcorn.year.review'].sudo().browse(review_id).exists()
        partner = request.env.user.partner_id.sudo()
        test_member = request.env['popcorn.year.review.test.member'].sudo().search([
            ('review_id', '=', review_id), ('partner_id', '=', partner.id),
        ], limit=1)
        preview_run = bool(test_member or partner in review.preview_partner_ids)
        if form.get('test_run') == '1' and not preview_run:
            raise request.not_found()
        if not review or (not preview_run and (
            not review.show_from or review.show_from > fields.Datetime.now()
        )):
            raise request.not_found()
        data = self._member_report_data(review, partner, test_member)
        line, name, clubs, hours, topic_count, hosts, topics, badges, percentage = (
            data[key] for key in ('line', 'member_name', 'clubs', 'hours', 'topic_count',
                                  'hosts', 'topics', 'badges', 'percentage')
        )
        for host in hosts:
            if (host.get('id') or 0) > 0:
                record = request.env['res.partner'].sudo().browse(host['id'])
                host['image'] = self._embedded_image(record.host_profile_image or record.image_256)
        badge_records = {badge.id: badge for badge in request.env['popcorn.badge'].sudo().browse(
            [badge['id'] for badge in badges]
        ).exists()}
        for badge in badges:
            record = badge_records.get(badge['id'])
            if record:
                badge['image'] = self._embedded_image(record.image)
        popcorn_type = line.type_id
        upload = request.httprequest.files.get('photo')
        photo = ''
        if upload and upload.filename:
            photo = self._normalise_image(upload.read(8 * 1024 * 1024 + 1))
        elif form.get('photo_data'):
            try:
                encoded_photo = form['photo_data']
                if len(encoded_photo) > 2 * 1024 * 1024:
                    raise ValueError
                photo = self._normalise_image(base64.b64decode(encoded_photo, validate=True))
            except (ValueError, binascii.Error) as error:
                raise BadRequest('Invalid report photo.') from error
        color = popcorn_type.primary_color or '#79428D'
        rgb = [int(color[index:index + 2], 16) / 255 for index in (1, 3, 5)]
        linear = [channel / 12.92 if channel <= .04045 else ((channel + .055) / 1.055) ** 2.4
                  for channel in rgb]
        luminance = sum(channel * weight for channel, weight in zip(linear, (.2126, .7152, .0722)))
        ink = '#000000' if luminance >= .179 else '#ffffff'
        with file_open('popcorn/static/src/images/popcorn-year-review-logo.png', 'rb') as logo:
            report_logo = base64.b64encode(logo.read()).decode('ascii')
        return {
            'report_logo': report_logo, 'review': review, 'year': review.year, 'member_name': name,
            'popcorn_type': popcorn_type, 'type_image': self._embedded_image(popcorn_type.image),
            'color': color, 'ink': ink, 'percentage': percentage,
            'clubs': clubs, 'hours': hours, 'topic_count': topic_count,
            'hosts': hosts, 'topics': topics, 'badges': badges,
            'photo': photo, 'preview_run': preview_run,
            'csrf_token': request.csrf_token(), 'exporting': False, 'report_lang': request.env.lang,
            'in_wechat': 'micromessenger' in request.httprequest.user_agent.string.lower(),
        }

    def _embedded_image(self, value):
        if not value:
            return ''
        try:
            return self._normalise_image(base64.b64decode(value))
        except (BadRequest, ValueError, binascii.Error):
            return ''

    def _normalise_image(self, data):
        if not data or len(data) > 8 * 1024 * 1024:
            raise BadRequest('Choose an image smaller than 8 MB.')
        try:
            with Image.open(io.BytesIO(data)) as image:
                if image.width * image.height > 30_000_000:
                    raise ValueError
                image = ImageOps.exif_transpose(image)
                image.thumbnail((600, 600))
                output = io.BytesIO()
                image.convert('RGBA').save(output, format='PNG')
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as error:
            raise BadRequest('Choose a readable image.') from error
        return base64.b64encode(output.getvalue()).decode('ascii')

    def _serialize_step(self, step, stats, *, is_opening=False, is_closing=False):
        image_url = stats['top_host'].get('image_url') if is_opening or step.metric_key == 'top_host' else None
        return {
            'id': step.id,
            'name': step.name or '',
            'title': step.title,
            'text': step.text or '',
            'image_url': False if is_closing else image_url or (
                f'/web/image/popcorn.year.review.step/{step.id}/image' if step.image else False
            ),
            'metric_key': step.metric_key,
            'metric': stats.get(step.metric_key, {}),
        }

    def _get_stats(self, partner, review):
        registrations = review._registrations(partner)
        now = fields.Datetime.now()
        ended = registrations.filtered(lambda registration: registration.event_id.date_end and registration.event_id.date_end <= now)
        no_shows = ended.filtered('is_no_show_attendance')
        present = ended - no_shows
        late_count = len(present.filtered('is_late_attendance'))
        on_time_count = len(present) - late_count
        attendance_rate = round(len(present) * 100 / len(ended)) if ended else 0

        hosts = Counter()
        host_records = {}
        club_types = Counter()
        hours = 0.0
        selection = dict(
            request.env['event.registration']
            .fields_get(['club_type'])['club_type']['selection']
        )

        for registration in registrations:
            host = registration.event_id.host_id
            if host:
                hosts[host.id] += 1
                host_records[host.id] = host
            if registration.club_type:
                club_types[registration.club_type] += 1
            event = registration.event_id
            if event.date_begin and event.date_end and event.date_end >= event.date_begin:
                hours += (event.date_end - event.date_begin).total_seconds() / 3600

        host_items = [
            {
                'id': host_id,
                'name': host_records[host_id].name,
                'count': count,
                'image_url': (
                    f'/web/image/res.partner/{host_id}/host_profile_image'
                    if host_records[host_id].host_profile_image
                    else f'/web/image/res.partner/{host_id}/image_512'
                ),
            }
            for host_id, count in hosts.most_common()
        ]
        type_items = [
            {'key': key, 'name': selection.get(key, key), 'count': count}
            for key, count in club_types.most_common()
        ]
        badges = [
            {
                'id': badge.id,
                'name': badge.name,
                'image_url': (
                    f'/web/image/popcorn.badge/{badge.id}/image'
                    if badge.image else False
                ),
            }
            for badge in partner.permanently_earned_badge_ids
        ]

        return {
            'none': {},
            'total_clubs': {'value': len(registrations)},
            'top_host': host_items[0] if host_items else {},
            'hosts': {'items': host_items},
            'club_types': {'items': type_items},
            'topics': {'items': self._get_topic_items(registration.event_id for registration in registrations)},
            'attendance': {
                'attended': len(present),
                'on_time': on_time_count,
                'late': late_count,
                'no_show': len(no_shows),
                'rate': attendance_rate,
            },
            'badges': {'items': badges, 'count': len(badges)},
            'hours': {'value': round(hours, 1)},
        }

    def _get_topic_items(self, events):
        categories = request.env['event.tag.category'].sudo().with_context(lang='en_US').search([
            ('name', '=', 'Topics'),
        ])
        if not categories:
            return []

        counts = Counter()
        names = {}
        for event in events:
            for tag in event.tag_ids:
                if tag.category_id not in categories:
                    continue
                counts[tag.id] += 1
                names[tag.id] = tag.card_display_name or tag.name

        return [
            {'key': tag_id, 'name': names[tag_id], 'count': counts[tag_id]}
            for tag_id in sorted(counts, key=lambda tag_id: (-counts[tag_id], names[tag_id].casefold(), tag_id))
        ]
