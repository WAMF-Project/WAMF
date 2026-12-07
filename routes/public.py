"""Public/user-facing routes that remain available without admin auth."""

import logging
from datetime import datetime

from flask import Blueprint, abort, jsonify, redirect, render_template, request, url_for

from app.log_values import log_value

public_bp = Blueprint('public', __name__)


def _format_detection_timestamp(value):
    try:
        return datetime.fromisoformat(value).strftime('%d %b %Y · %H:%M')
    except (TypeError, ValueError):
        return value


@public_bp.route('/')
def index():
    import webui

    today = datetime.now()
    date_str = today.strftime('%Y-%m-%d')
    earliest_date = webui.get_earliest_detection_date()
    recent_records = webui.recent_detections(4)
    daily_summary = webui.get_daily_summary(today)
    activity_by_hour = webui.get_activity_by_hour(date_str)
    top_species = webui.get_top_species(date_str)
    latest_visitor = webui.get_latest_visitor()

    return render_template(
        'index.html',
        recent_detections=recent_records,
        daily_summary=daily_summary,
        activity_by_hour=activity_by_hour,
        top_species=top_species,
        latest_visitor=latest_visitor,
        current_hour=today.hour,
        date=date_str,
        earliest_date=earliest_date
    )


@public_bp.route('/recent')
def recent_feed():
    import webui

    today = datetime.now()
    date_str = today.strftime('%Y-%m-%d')
    per_page = 25
    total_records = webui.get_detection_count()
    total_pages = max(1, (total_records + per_page - 1) // per_page)
    raw_page = request.args.get('page')
    page = request.args.get('page', type=int)

    if (
        raw_page is not None
        and (page is None or page < 1)
    ):
        query = request.args.to_dict(flat=True)
        query['page'] = 1
        return redirect(url_for('public.recent_feed', **query))

    if page is None:
        page = 1

    if page > total_pages:
        query = request.args.to_dict(flat=True)
        query['page'] = total_pages
        return redirect(url_for('public.recent_feed', **query))

    offset = (page - 1) * per_page
    pagination_args = request.args.to_dict(flat=True)
    pagination_args.pop('page', None)

    return render_template(
        'recent_feed.html',
        recent_detections=webui.recent_detections(per_page, offset),
        current_hour=today.hour,
        date=date_str,
        earliest_date=webui.get_earliest_detection_date(),
        page=page,
        total_pages=total_pages,
        total_records=total_records,
        pagination_args=pagination_args,
    )


@public_bp.route('/detections/by_hour/<date>/<int:hour>')
def show_detections_by_hour(date, hour):
    import webui

    records = webui.get_records_for_date_hour(date, hour)
    return render_template(
        'detections_by_hour.html',
        date=date,
        hour=hour,
        records=records
    )


@public_bp.route('/species/<path:scientific_name>')
def species_profile(scientific_name):
    import webui

    if not scientific_name or scientific_name != scientific_name.strip():
        abort(404)

    stats_row = webui.get_species_stats(scientific_name)
    if not stats_row or stats_row['total_detections'] == 0:
        abort(404)

    stats = dict(stats_row)
    species_info = webui.get_species_info(scientific_name)
    common_name = (
        webui.get_common_name(scientific_name)
        or (species_info.get('common_name') if species_info else None)
        or scientific_name
    )

    if webui.species_needs_metadata(species_info):
        webui.queue_metadata_refresh(scientific_name)

    activity_rows = webui.get_species_activity_by_hour(scientific_name)
    totals_by_hour = {
        int(item['hour']): item['total']
        for item in activity_rows
    }
    hourly_activity = [
        {
            'hour': f'{hour:02d}',
            'total': totals_by_hour.get(hour, 0),
        }
        for hour in range(24)
    ]
    peak_hour = (
        max(totals_by_hour, key=totals_by_hour.get)
        if totals_by_hour
        else None
    )

    return render_template(
        'species_profile.html',
        scientific_name=scientific_name,
        common_name=common_name,
        species_info=species_info,
        stats=stats,
        first_seen_display=_format_detection_timestamp(stats['first_seen']),
        last_seen_display=_format_detection_timestamp(stats['last_seen']),
        hourly_activity=hourly_activity,
        max_hourly_detections=max(totals_by_hour.values(), default=0),
        peak_hour=peak_hour,
        view_detections_url=url_for(
            'public.species_detections',
            scientific_name=scientific_name,
        ),
    )


@public_bp.route('/species/<path:scientific_name>/detections')
def species_detections(scientific_name):
    import webui

    stats_row = webui.get_species_stats(scientific_name)
    if not stats_row or stats_row['total_detections'] == 0:
        abort(404)

    stats = dict(stats_row)
    per_page = 25
    total_records = stats['total_detections']
    total_pages = max(1, (total_records + per_page - 1) // per_page)
    raw_page = request.args.get('page')
    page = request.args.get('page', type=int)

    if raw_page is not None and (page is None or page < 1):
        return redirect(url_for(
            'public.species_detections',
            scientific_name=scientific_name,
            page=1,
        ))

    if page is None:
        page = 1

    if page > total_pages:
        return redirect(url_for(
            'public.species_detections',
            scientific_name=scientific_name,
            page=total_pages,
        ))

    common_name = webui.get_common_name(scientific_name) or scientific_name
    records = webui.get_records_for_scientific_name(
        scientific_name,
        page,
        per_page,
    )

    return render_template(
        'detections_by_scientific_name.html',
        all_history=True,
        scientific_name=scientific_name,
        common_name=common_name,
        records=records,
        species_stats=stats,
        first_seen_display=_format_detection_timestamp(stats['first_seen']),
        last_seen_display=_format_detection_timestamp(stats['last_seen']),
        page=page,
        total_pages=total_pages,
        total_records=total_records,
    )


@public_bp.route(
    '/detections/by_scientific_name/<scientific_name>/<date>',
    defaults={'end_date': None}
)
@public_bp.route('/detections/by_scientific_name/<scientific_name>/<date>/<end_date>')
def show_detections_by_scientific_name(scientific_name, date, end_date):
    import webui

    page = request.args.get(
        'page',
        1,
        type=int
    )
    if webui.logger.isEnabledFor(logging.DEBUG):
        webui.logger.debug("scientific_name = [%s]", log_value(scientific_name))
        webui.logger.debug("date = [%s]", log_value(date))

    if end_date is not None:
        return jsonify({"error": "Date range queries are not yet implemented."}), 501

    per_page = 25
    total_records = (
        webui.get_detection_count_for_scientific_name_and_date(
            scientific_name,
            date
        )
    )

    total_pages = (
        total_records + per_page - 1
    ) // per_page
    records = webui.get_records_for_scientific_name_and_date(
        scientific_name,
        date,
        page,
        per_page
    )
    species_stats = webui.get_species_stats_for_date(scientific_name, date)
    activity_rows = webui.get_species_activity_by_hour_for_date(
        scientific_name,
        date,
    )
    totals_by_hour = {
        int(item['hour']): item['total']
        for item in activity_rows
    }
    species_activity = [
        {
            'hour': f'{hour:02d}',
            'total': totals_by_hour.get(hour, 0),
        }
        for hour in range(24)
    ]
    common_name = webui.get_common_name(scientific_name) or scientific_name

    return render_template(
        'detections_by_scientific_name.html',
        all_history=False,
        scientific_name=scientific_name,
        date=date,
        end_date=end_date,
        common_name=common_name,
        records=records,
        species_stats=species_stats,
        species_activity=species_activity,
        max_hourly_detections=max(totals_by_hour.values(), default=0),
        peak_hour=(
            max(totals_by_hour, key=totals_by_hour.get)
            if totals_by_hour
            else None
        ),
        page=page,
        total_pages=max(1, total_pages),
        total_records=total_records
    )


@public_bp.route('/daily_summary')
@public_bp.route('/daily_summary/')
def show_daily_summary_today():
    today = datetime.now().strftime('%Y-%m-%d')
    target = url_for('public.show_daily_summary', date=today)
    query = request.query_string.decode('utf-8')

    if query:
        target = f'{target}?{query}'

    return redirect(target)


@public_bp.route('/daily_summary/<date>')
def show_daily_summary(date):
    import webui

    now = datetime.now()
    today = now.strftime('%Y-%m-%d')

    try:
        date_datetime = datetime.strptime(date, '%Y-%m-%d')
    except ValueError:
        abort(404)

    if date_datetime.strftime('%Y-%m-%d') != date:
        abort(404)

    if date_datetime.date() > now.date():
        return redirect(url_for('public.show_daily_summary', date=today))

    daily_summary = webui.get_daily_summary(date_datetime)
    earliest_date = webui.get_earliest_detection_date()
    activity_dates = webui.get_adjacent_activity_dates(date)
    next_activity_date = activity_dates['next_date']

    if next_activity_date and next_activity_date > today:
        next_activity_date = None

    total_detections = sum(
        species['total_detections']
        for species in daily_summary.values()
    )
    hourly_totals = [
        sum(
            species['hourly_detections'][hour]
            for species in daily_summary.values()
        )
        for hour in range(24)
    ]
    peak_hour = (
        max(range(24), key=lambda hour: hourly_totals[hour])
        if total_detections
        else None
    )

    for species in daily_summary.values():
        species['max_hourly_detections'] = max(species['hourly_detections'])
        species['peak_hour'] = (
            max(
                range(24),
                key=lambda hour: species['hourly_detections'][hour],
            )
            if species['total_detections']
            else None
        )

    return render_template(
        'daily_summary.html',
        daily_summary=daily_summary,
        date=date,
        today=today,
        earliest_date=earliest_date,
        display_date=date_datetime.strftime('%A, %d %B %Y'),
        total_detections=total_detections,
        species_count=len(daily_summary),
        peak_hour=peak_hour,
        previous_activity_date=activity_dates['previous_date'],
        next_activity_date=next_activity_date,
    )


@public_bp.route('/activity', defaults={'date': None})
@public_bp.route('/activity/<date>')
def activity(date):
    import webui

    today = datetime.now()
    today_str = today.strftime('%Y-%m-%d')

    if date is None:
        target = url_for('public.activity', date=today_str)
        query = request.query_string.decode('utf-8')
        if query:
            target = f'{target}?{query}'
        return redirect(target)

    try:
        selected_date = datetime.strptime(date, '%Y-%m-%d')
    except ValueError:
        abort(404)

    if selected_date.strftime('%Y-%m-%d') != date:
        abort(404)

    if selected_date.date() > today.date():
        return redirect(url_for('public.activity', date=today_str))

    date_str = selected_date.strftime('%Y-%m-%d')
    activity_by_hour = webui.get_activity_by_hour(date_str)
    top_species = webui.get_top_species(date_str)
    species_peak_hours = webui.get_species_peak_hours(date_str)
    daily_summary = webui.get_daily_summary(selected_date)
    activity_dates = webui.get_adjacent_activity_dates(date_str)
    next_activity_date = activity_dates['next_date']

    if next_activity_date and next_activity_date > today_str:
        next_activity_date = None

    totals_by_hour = {
        int(item['hour']): item['total']
        for item in activity_by_hour
    }
    hourly_activity = [
        {
            'hour': f'{hour:02d}',
            'total': totals_by_hour.get(hour, 0),
        }
        for hour in range(24)
    ]
    total_detections = sum(
        item['total']
        for item in activity_by_hour
    )
    busiest_hour = (
        max(activity_by_hour, key=lambda item: item['total'])
        if total_detections
        else None
    )

    return render_template(
        'activity.html',
        activity_by_hour=hourly_activity,
        max_hourly_detections=max(totals_by_hour.values(), default=0),
        top_species=top_species,
        total_detections=total_detections,
        busiest_hour=busiest_hour,
        species_count=len(daily_summary),
        species_peak_hours=species_peak_hours,
        date=date_str,
        display_date=selected_date.strftime('%A, %d %B %Y'),
        today=today_str,
        earliest_date=webui.get_earliest_detection_date(),
        previous_activity_date=activity_dates['previous_date'],
        next_activity_date=next_activity_date,
    )


@public_bp.route('/live')
def live_view():
    import webui

    live_view_url = webui.config.get('camera', {}).get(
        'live_view_url',
        webui.config.get('live_view', {}).get('url', ''),
    )

    return render_template(
        'live_view.html',
        live_view_url=live_view_url,
    )
