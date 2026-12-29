import base64
import binascii
import io
import subprocess
from collections import Counter

from PIL import Image, ImageOps, UnidentifiedImageError
from werkzeug.exceptions import BadRequest, ServiceUnavailable

from odoo import fields, http
from odoo.http import content_disposition, request
from odoo.tools import find_in_path


class PopcornYearReviewController(http.Controller):

    @http.route('/popcorn/year-review/get', type='json', auth='user', website=True, methods=['POST'])
    def get_year_review(self, replay=False):
        partner = request.env.user.partner_id.sudo()
        test_member = request.env['popcorn.year.review.test.member'].sudo().search([
            ('partner_id', '=', partner.id), ('review_id.slide_ids', '!=', False),
        ], order='review_id desc, id desc', limit=1)
        review = test_member.review_id or request.env['popcorn.year.review'].sudo().search([
            ('show_from', '<=', fields.Datetime.now()),
            ('slide_ids', '!=', False),
        ], limit=1)
        if not review:
            return {'show': False, 'available': False}
        if not test_member and replay is not True and review.year <= (partner.year_review_seen_year or 0):
            return {'show': False, 'available': True}
        stats = self._get_stats(partner, review)
        if test_member:
            test_member._apply_stats_overrides(stats)
        return {
            'show': True,
            'available': True,
            'year': review.year,
            'report_url': f'/popcorn/year-review/{review.id}/report' + ('?test_run=1' if test_member else ''),
            'csrf_token': request.csrf_token(),
            'steps': [
                self._serialize_step(
                    step, stats, is_opening=index == 0, is_closing=index == len(review.slide_ids) - 1,
                )
                for index, step in enumerate(review.slide_ids)
            ],
        }

    @http.route('/popcorn/year-review/<int:review_id>/preview', type='http', auth='user', methods=['GET'])
    def preview(self, review_id, partner_id=None):
        review = self._preview_review(review_id)
        partner = self._preview_partner(partner_id)
        defaults = {
            'member_name': 'Alex', 'type_line_id': 0, 'clubs': 42, 'hours': 67.5,
            'topic_count': 3, 'percentage': None, 'hosts': 'Davie\nOmar\nAnji',
            'topics': 'Communication Skills | 8\nFilm & TV | 5\nArt | 3',
            'badges': 'Club Regular\nVariety\nConnector',
        }
        if partner:
            data = self._member_report_data(review.sudo(), partner.sudo())
            defaults.update(data, type_line_id=data['line'].id or 0)
            defaults.update(
                hosts='\n'.join(item['name'] for item in data['hosts']),
                topics='\n'.join(f"{item['name']} | {item['count']}" for item in data['topics']),
                badges='\n'.join(item['name'] for item in data['badges']),
            )
        return request.render('popcorn.year_review_debug_form', {
            'review': review, 'partner': partner, 'defaults': defaults,
        }, headers=self._private_headers())

    @http.route('/popcorn/year-review/<int:review_id>/report', type='http', auth='user', methods=['POST'])
    def report(self, review_id, **form):
        values = self._report_values(review_id, form)
        html = request.env['ir.qweb']._render('popcorn.year_review_report_page', values)
        if not values['preview'] and not values['test_member']:
            partner = request.env.user.partner_id.sudo()
            if values['year'] > (partner.year_review_seen_year or 0):
                partner.year_review_seen_year = values['year']
        return request.make_response(str(html), headers=self._private_headers() + [
            ('Content-Type', 'text/html; charset=utf-8'),
        ])

    @http.route('/popcorn/year-review/<int:review_id>/download', type='http', auth='user', methods=['POST'])
    def download(self, review_id, **form):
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
        disposition = 'inline' if form.get('open_image') == '1' else 'attachment'
        return request.make_response(result.stdout, headers=self._private_headers() + [
            ('Content-Type', 'image/png'),
            ('Content-Disposition', content_disposition(f"popcorn-year-in-review-{values['year']}.png", disposition)),
        ])

    def _private_headers(self):
        return [('Cache-Control', 'private, no-store'), ('X-Content-Type-Options', 'nosniff')]

    def _preview_review(self, review_id):
        if not request.session.debug or not request.env.user.has_group('base.group_system'):
            raise request.not_found()
        review = request.env['popcorn.year.review'].browse(review_id).exists()
        if not review:
            raise request.not_found()
        return review

    def _preview_partner(self, partner_id):
        try:
            partner_id = int(partner_id or 0)
        except (ValueError, TypeError) as error:
            raise BadRequest('Enter a valid member ID.') from error
        partner = request.env['res.partner'].browse(partner_id).exists()
        if partner_id and not partner:
            raise request.not_found()
        partner.check_access('read')
        return partner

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
            else len(stats['topics']['items']), 'hosts': stats['hosts']['items'][:3],
            'topics': stats['topics']['items'][:3], 'badges': stats['badges']['items'],
            'percentage': line.percentage if line and review.percentages_calculated_at else None,
        }

    def _report_values(self, review_id, form):
        preview = form.get('preview') == '1'
        debug_fields = {}
        test_member = False
        if preview:
            review = self._preview_review(review_id)
            debug_fields = {key: str(form.get(key, ''))[:2000] for key in (
                'member_name', 'type_line_id', 'clubs', 'hours', 'topic_count', 'hosts',
                'topics', 'badges', 'percentage', 'partner_id',
            )}
            try:
                line = review.type_line_ids.filtered(lambda item: item.id == int(debug_fields['type_line_id'] or 0))
                clubs = int(debug_fields['clubs'] or 0)
                hours = float(debug_fields['hours'] or 0)
                topic_count = int(debug_fields['topic_count'] or 0)
                percentage = float(debug_fields['percentage']) if debug_fields['percentage'] else None
            except ValueError as error:
                raise BadRequest('Enter valid numbers for the preview.') from error
            if not (0 <= clubs <= 10000 and 0 <= hours <= 10000 and 0 <= topic_count <= 10000
                    and (percentage is None or 0 <= percentage <= 100)):
                raise BadRequest('Preview values are out of range.')
            name = debug_fields['member_name'] or 'Alex'
            hosts, topics, badges = (
                [{'name': item.strip()} for item in debug_fields[key].splitlines() if item.strip()][:limit]
                for key, limit in (('hosts', 3), ('topics', 3), ('badges', 12))
            )
            for topic in topics:
                label, separator, count = topic['name'].rpartition('|')
                if separator and count.strip().isdecimal():
                    topic.update(name=label.strip(), count=count.strip())
            partner = self._preview_partner(debug_fields['partner_id'])
            if partner:
                live_hosts = self._member_report_data(review.sudo(), partner.sudo())['hosts']
                host_ids = {host['name']: host['id'] for host in live_hosts}
                for host in hosts:
                    host['id'] = host_ids.get(host['name'])
        else:
            review = request.env['popcorn.year.review'].sudo().browse(review_id).exists()
            partner = request.env.user.partner_id.sudo()
            test_member = request.env['popcorn.year.review.test.member'].sudo().search([
                ('review_id', '=', review_id), ('partner_id', '=', partner.id),
            ], limit=1)
            if form.get('test_run') == '1' and not test_member:
                raise request.not_found()
            if not review or (not test_member and (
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
        return {
            'review': review, 'year': review.year, 'member_name': name,
            'popcorn_type': popcorn_type, 'type_image': self._embedded_image(popcorn_type.image),
            'color': color, 'ink': ink, 'percentage': percentage,
            'clubs': clubs, 'hours': hours, 'topic_count': topic_count,
            'hosts': hosts, 'topics': topics, 'badges': badges,
            'photo': photo, 'preview': preview, 'test_member': bool(test_member), 'debug_fields': debug_fields,
            'csrf_token': request.csrf_token(), 'exporting': False,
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
        image_url = stats['top_host'].get('image_url') if is_opening else None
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
        attended = registrations.filtered(
            lambda registration: (
                registration.state == 'done'
                and not registration.is_no_show_attendance
            )
        )
        no_show_count = len(registrations.filtered('is_no_show_attendance'))
        late_count = len(attended.filtered('is_late_attendance'))
        on_time_count = len(attended) - late_count
        attendance_total = len(attended) + no_show_count
        attendance_rate = (
            round(len(attended) * 100 / attendance_total)
            if attendance_total else 0
        )

        hosts = Counter()
        host_records = {}
        club_types = Counter()
        hours = 0.0
        selection = dict(
            request.env['event.registration']
            .fields_get(['club_type'])['club_type']['selection']
        )

        for registration in attended:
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
            'total_clubs': {'value': len(attended)},
            'top_host': host_items[0] if host_items else {},
            'hosts': {'items': host_items},
            'club_types': {'items': type_items},
            'topics': {'items': self._get_topic_items(attended.mapped('event_id'))},
            'attendance': {
                'attended': len(attended),
                'on_time': on_time_count,
                'late': late_count,
                'no_show': no_show_count,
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
