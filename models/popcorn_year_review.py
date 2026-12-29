import base64
import json
import operator
import re
from collections import Counter, defaultdict
from datetime import datetime

import pytz

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import file_open


class PopcornYearReview(models.Model):
    _name = 'popcorn.year.review'
    _description = 'Popcorn Year in Review'
    _rec_name = 'year'
    _order = 'year desc'

    year = fields.Integer(required=True, default=lambda self: fields.Date.today().year)
    show_from = fields.Datetime()
    test_member_ids = fields.One2many('popcorn.year.review.test.member', 'review_id', copy=False)
    slide_ids = fields.One2many('popcorn.year.review.step', 'review_id')
    type_line_ids = fields.One2many('popcorn.year.review.type.line', 'review_id')
    rule_ids = fields.One2many('popcorn.year.review.type.rule', 'review_id')
    family_ids = fields.One2many('popcorn.year.review.topic.family', 'review_id')
    percentages_calculated_at = fields.Datetime(readonly=True, copy=False)

    _sql_constraints = [
        ('unique_year', 'unique(year)', 'There is already a review for this year.'),
        ('valid_year', 'CHECK(year BETWEEN 2000 AND 9998)', 'Enter a valid review year.'),
    ]

    def _year_bounds(self):
        self.ensure_one()
        tz = pytz.timezone('Asia/Shanghai')
        return tuple(
            tz.localize(datetime(year, 1, 1)).astimezone(pytz.UTC).replace(tzinfo=None)
            for year in (self.year, self.year + 1)
        )

    def _registrations(self, partner=None, membership_only=False):
        start, end = self._year_bounds()
        domain = [
            ('partner_id', '!=', False),
            ('state', 'in', ['open', 'done']),
            ('is_on_waitlist', '=', False),
            ('event_id.date_begin', '>=', start),
            ('event_id.date_begin', '<', end),
        ]
        if partner is not None:
            domain.append(('partner_id', '=', partner.id))
        if membership_only:
            domain.append(('membership_id', '!=', False))
        else:
            domain.append(('event_id.date_end', '<=', fields.Datetime.now()))
        return self.env['event.registration'].search(domain)

    def _types_by_partner(self, registrations):
        self.ensure_one()
        rules = self.rule_ids.sorted(lambda rule: (rule.sequence, rule.id))
        tag_families = defaultdict(set)
        for family in self.family_ids:
            for tag in family.tag_ids:
                tag_families[tag.id].add(family.id)

        topic_category_ids = set(self.env['event.tag.category'].with_context(lang='en_US').search([
            ('name', '=', 'Topics'),
        ]).ids)
        partner_events = defaultdict(set)
        event_tags = {}
        for registration in registrations:
            event_id = registration.event_id.id
            partner_events[registration.partner_id.id].add(event_id)
            if event_id not in event_tags:
                event_tags[event_id] = {
                    tag.id for tag in registration.event_id.tag_ids
                    if tag.category_id.id in topic_category_ids or tag.id in tag_families
                }

        family_votes = {
            event_id: set().union(*(tag_families.get(tag_id, ()) for tag_id in tags))
            for event_id, tags in event_tags.items()
        }
        overall_votes = Counter()
        for events in partner_events.values():
            for event_id in events:
                overall_votes.update(family_votes[event_id])

        family_names = {family.id: family.name.casefold() for family in self.family_ids}
        return {
            partner_id: self._classify_popcorn_type(
                events, event_tags, family_votes, overall_votes, family_names, rules,
            )
            for partner_id, events in partner_events.items()
        }

    def _classify_popcorn_type(self, events, event_tags, family_votes, overall_votes, family_names, rules):
        counts = Counter()
        for event_id in events:
            counts.update(family_votes[event_id])
        ranked = sorted(counts, key=lambda key: (-counts[key], -overall_votes[key], family_names[key], key))
        first, second, third = (ranked + [None, None, None])[:3]
        top, runner_up, third_votes = (counts[key] for key in (first, second, third))
        total = sum(counts.values()) or 1
        metrics = {
            'clubs': len(events),
            'tagged': sum(bool(event_tags[event_id]) for event_id in events),
            'tags': len(set().union(*(event_tags[event_id] for event_id in events))),
            'families': len(counts),
            'top_share': 100 * top / total,
            'top_two_share': 100 * (top + runner_up) / total,
            'runner_up_votes': runner_up,
            'runner_up_ratio': 100 * runner_up / (top or 1),
            'runner_up_ahead': runner_up > third_votes,
            'tie': bool(top and top == runner_up),
            'leading_family': first,
            'leading_pair': {first, second},
        }
        for rule in rules:
            if all(condition._matches(metrics) for condition in rule.condition_ids):
                return rule.type_line_id
        return self.env['popcorn.year.review.type.line']

    def action_calculate_type_percentages(self):
        self.ensure_one()
        self.check_access('write')
        results = self.sudo()._types_by_partner(self.sudo()._registrations(membership_only=True))
        if not results:
            raise UserError(self.env._('No membership bookings were found for this year.'))
        if not all(results.values()):
            raise UserError(self.env._('Some members did not match a type. Review the assignment rules.'))
        counts = Counter(line.id for line in results.values())
        for line in self.type_line_ids:
            line.percentage = round(100 * counts[line.id] / len(results), 1)
        self.percentages_calculated_at = fields.Datetime.now()

    def action_debug_preview(self):
        self.ensure_one()
        self.check_access('write')
        return {
            'type': 'ir.actions.act_window',
            'name': self.env._('Preview Year in Review'),
            'res_model': 'popcorn.year.review.preview',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_review_id': self.id},
        }

    def action_load_2026_types(self):
        self.ensure_one()
        self.check_access('write')
        if self.year != 2026 or self.type_line_ids or self.rule_ids or self.family_ids:
            raise UserError(self.env._('The starter configuration requires an empty 2026 review.'))
        with file_open('popcorn/data/year_review_2026.json', 'r', filter_ext=('.json',)) as data:
            setup = json.load(data)
        tags = self.env['event.tag'].with_context(lang='en_US').search([
            ('category_id.name', '=', 'Topics'),
        ])
        families = {}
        for name, names in setup['families'].items():
            families[name] = self.family_ids.create({
                'review_id': self.id, 'name': name,
                'tag_ids': [fields.Command.set(tags.filtered(lambda tag: tag.name in names).ids)],
            }).id
        lines = {}
        types = self.env['popcorn.year.review.type']
        for code, values in setup['types'].items():
            existing = types.search([('code', '=', code)], limit=1)
            if not existing and code != 'original':
                with file_open(
                    f'popcorn/static/src/images/year_review_types/{code}.png', 'rb',
                    filter_ext=('.png',),
                ) as image:
                    values['image'] = base64.b64encode(image.read())
            popcorn_type = existing or types.create(dict(values, code=code))
            lines[code] = self.type_line_ids.create({
                'review_id': self.id, 'type_id': popcorn_type.id,
            }).id
        for index, (name, code, conditions) in enumerate(setup['rules'], 1):
            self.rule_ids.create({
                'review_id': self.id, 'name': name, 'sequence': index * 10,
                'type_line_id': lines[code],
                'condition_ids': [fields.Command.create({
                    'metric_key': key, 'operator': op, 'value': value,
                    'topic_family_id': families.get(first),
                    'second_topic_family_id': families.get(second),
                }) for key, op, value, first, second in conditions],
            })


class PopcornYearReviewTestMember(models.Model):
    _name = 'popcorn.year.review.test.member'
    _description = 'Year in Review Test Member'
    _rec_name = 'partner_id'

    review_id = fields.Many2one('popcorn.year.review', required=True, ondelete='cascade')
    partner_id = fields.Many2one('res.partner', required=True, ondelete='cascade', string='Member')
    clubs = fields.Char(string='Clubs Joined')
    hours = fields.Char(string='Hours Together')
    topic_count = fields.Char(string='Topics Explored')
    hosts = fields.Text(help='One host per line. Optionally add | count.')
    topics = fields.Text(help='One topic per line. Optionally add | count.')
    badges = fields.Text(help='One badge per line.')
    type_line_id = fields.Many2one('popcorn.year.review.type.line', string='Popcorn Type', ondelete='set null')

    _sql_constraints = [
        ('unique_member', 'unique(review_id, partner_id)', 'This member is already on the review test list.'),
    ]

    @api.constrains('clubs', 'hours', 'topic_count', 'type_line_id', 'review_id')
    def _check_overrides(self):
        for record in self:
            try:
                for raw, parse in ((record.clubs, int), (record.topic_count, int), (record.hours, float)):
                    if raw and not 0 <= parse(raw) <= 10000:
                        raise ValueError
            except (ValueError, OverflowError) as error:
                raise ValidationError(self.env._('Enter a number from 0 to 10,000 or leave the field blank.')) from error
            if record.type_line_id and record.type_line_id.review_id != record.review_id:
                raise ValidationError(self.env._('Select a type from this review.'))

    def _apply_stats_overrides(self, stats):
        self.ensure_one()
        if self.clubs:
            stats['total_clubs'] = {'value': int(self.clubs)}
        if self.hours:
            stats['hours'] = {'value': float(self.hours)}
        for key in ('hosts', 'topics', 'badges'):
            if not self[key]:
                continue
            originals = {item['name']: item for item in stats[key]['items']}
            items = []
            for index, text in enumerate(self[key].splitlines(), 1):
                if not text.strip():
                    continue
                label, separator, count = text.rpartition('|')
                has_count = key != 'badges' and separator and count.strip().isdecimal()
                name = label.strip() if has_count else text.strip()
                item = {
                    'id': -index, 'key': -index, 'name': name, 'image_url': False,
                    **originals.get(name, {}),
                }
                if has_count:
                    item['count'] = int(count.strip())
                items.append(item)
            stats[key] = {'items': items, 'count': len(items)}
        stats['top_host'] = next(iter(stats['hosts']['items']), {})


class PopcornYearReviewPreview(models.TransientModel):
    _name = 'popcorn.year.review.preview'
    _description = 'Year in Review Preview'

    review_id = fields.Many2one('popcorn.year.review', required=True, ondelete='cascade')
    partner_id = fields.Many2one('res.partner', string='Member')

    def action_open_preview(self):
        self.ensure_one()
        self.check_access('read')
        self.review_id.check_access('write')
        return {
            'type': 'ir.actions.act_url',
            'url': f'/popcorn/year-review/{self.review_id.id}/preview?debug=1'
                   f'&partner_id={self.partner_id.id or 0}',
            'target': 'new',
        }


class PopcornYearReviewType(models.Model):
    _name = 'popcorn.year.review.type'
    _description = 'Popcorn Type'

    code = fields.Char(required=True)
    name = fields.Char(required=True, translate=True)
    description = fields.Text(translate=True)
    image = fields.Image(max_width=768, max_height=768)
    primary_color = fields.Char(required=True, default='#79428D')

    _sql_constraints = [('unique_code', 'unique(code)', 'Type codes must be unique.')]

    @api.constrains('primary_color')
    def _check_primary_color(self):
        for record in self:
            if not re.fullmatch(r'#[0-9a-fA-F]{6}', record.primary_color or ''):
                raise ValidationError(self.env._('Use a six-digit hex color, such as #79428D.'))


class PopcornYearReviewTypeLine(models.Model):
    _name = 'popcorn.year.review.type.line'
    _description = 'Year in Review Type'

    review_id = fields.Many2one('popcorn.year.review', required=True, ondelete='cascade')
    type_id = fields.Many2one('popcorn.year.review.type', required=True, ondelete='restrict')
    name = fields.Char(related='type_id.name')
    percentage = fields.Float(readonly=True, digits=(5, 1))

    _sql_constraints = [
        ('unique_review_type', 'unique(review_id, type_id)', 'A type can appear only once per review.'),
    ]


class PopcornYearReviewFamily(models.Model):
    _name = 'popcorn.year.review.topic.family'
    _description = 'Year in Review Topic Family'

    review_id = fields.Many2one('popcorn.year.review', required=True, ondelete='cascade')
    name = fields.Char(required=True)
    tag_ids = fields.Many2many('event.tag')


class PopcornYearReviewRule(models.Model):
    _name = 'popcorn.year.review.type.rule'
    _description = 'Popcorn Type Assignment Rule'
    _order = 'sequence, id'

    review_id = fields.Many2one('popcorn.year.review', required=True, ondelete='cascade')
    sequence = fields.Integer(default=10)
    name = fields.Char(required=True)
    type_line_id = fields.Many2one('popcorn.year.review.type.line', required=True, ondelete='cascade')
    condition_ids = fields.One2many('popcorn.year.review.type.condition', 'rule_id')

    @api.constrains('review_id', 'type_line_id')
    def _check_type_review(self):
        for rule in self:
            if rule.type_line_id.review_id != rule.review_id:
                raise ValidationError(self.env._('Select a type from this review.'))


class PopcornYearReviewCondition(models.Model):
    _name = 'popcorn.year.review.type.condition'
    _description = 'Popcorn Type Rule Condition'

    rule_id = fields.Many2one('popcorn.year.review.type.rule', required=True, ondelete='cascade')
    review_id = fields.Many2one(related='rule_id.review_id')
    metric_key = fields.Selection([
        ('clubs', 'Unique clubs booked'), ('tagged', 'Tagged clubs'),
        ('tags', 'Distinct tags'), ('families', 'Distinct families'),
        ('top_share', 'Top family share (%)'), ('top_two_share', 'Top two family share (%)'),
        ('runner_up_votes', 'Second family votes'), ('runner_up_ratio', 'Second vs first (%)'),
        ('runner_up_ahead', 'Second family ahead of third (0 or 1)'),
        ('tie', 'Tie for first (0 or 1)'), ('leading_family', 'Leading family'),
        ('leading_pair', 'Leading family pair'),
    ], required=True)
    operator = fields.Selection([
        ('eq', '='), ('lt', '<'), ('le', '≤'), ('gt', '>'), ('ge', '≥'),
    ], default='eq', required=True)
    value = fields.Float()
    topic_family_id = fields.Many2one('popcorn.year.review.topic.family', ondelete='restrict')
    second_topic_family_id = fields.Many2one('popcorn.year.review.topic.family', ondelete='restrict')

    @api.constrains('rule_id', 'metric_key', 'topic_family_id', 'second_topic_family_id')
    def _check_families(self):
        for condition in self:
            families = condition.topic_family_id | condition.second_topic_family_id
            if any(family.review_id != condition.review_id for family in families):
                raise ValidationError(self.env._('Select topic families from this review.'))
            if condition.metric_key == 'leading_family' and not condition.topic_family_id:
                raise ValidationError(self.env._('Select a topic family.'))
            if condition.metric_key == 'leading_pair' and len(families) != 2:
                raise ValidationError(self.env._('Select two distinct topic families.'))

    def _matches(self, metrics):
        self.ensure_one()
        actual = metrics[self.metric_key]
        if self.metric_key == 'leading_family':
            return actual == self.topic_family_id.id
        if self.metric_key == 'leading_pair':
            return actual == {self.topic_family_id.id, self.second_topic_family_id.id}
        compare = {'eq': operator.eq, 'lt': operator.lt, 'le': operator.le,
                   'gt': operator.gt, 'ge': operator.ge}
        return compare[self.operator](actual, self.value)


class PopcornYearReviewStep(models.Model):
    _name = 'popcorn.year.review.step'
    _description = 'Popcorn Year in Review Step'
    _order = 'sequence, id'

    review_id = fields.Many2one('popcorn.year.review', ondelete='cascade', index=True)
    year = fields.Integer(required=True, default=lambda self: fields.Date.today().year)
    show_from = fields.Datetime()
    sequence = fields.Integer(default=10)
    name = fields.Char(translate=True)
    metric_key = fields.Selection([
        ('none', 'Text and Image Only'), ('total_clubs', 'Total Clubs Joined'),
        ('top_host', 'Most Joined Host'), ('hosts', 'Clubs by Host'),
        ('club_types', 'Clubs by Type'), ('topics', 'Topics'),
        ('attendance', 'Attendance Record'), ('badges', 'Badges Earned'), ('hours', 'Club Hours'),
    ], required=True, default='none')
    title = fields.Char(required=True, translate=True)
    text = fields.Text(translate=True)
    image = fields.Image(attachment=True, max_width=1920, max_height=1920)

    @api.model
    def _link_legacy_slides(self):
        self.env.cr.execute("""
            INSERT INTO popcorn_year_review (year, show_from)
            SELECT year, MIN(show_from)
              FROM popcorn_year_review_step
             WHERE review_id IS NULL AND year BETWEEN 2000 AND 9998
             GROUP BY year
            ON CONFLICT (year) DO NOTHING
        """)
        self.env.cr.execute("""
            UPDATE popcorn_year_review_step AS step SET review_id = review.id
              FROM popcorn_year_review AS review
             WHERE step.review_id IS NULL AND step.year = review.year
        """)


class ResPartner(models.Model):
    _inherit = 'res.partner'

    year_review_seen_year = fields.Integer(string='Last Year in Review Seen', copy=False, readonly=True)
