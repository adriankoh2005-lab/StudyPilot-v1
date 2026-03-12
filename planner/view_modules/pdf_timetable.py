import io
from datetime import timedelta

try:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    PDF_EXPORT_AVAILABLE = True
except ImportError:
    colors = None
    A4 = None
    canvas = None
    PDF_EXPORT_AVAILABLE = False


def _wrap_text_lines(pdf_obj, text, max_width, font_name="Helvetica", font_size=8, max_lines=3):
    words = str(text or "").split()
    if not words:
        return [""]

    lines = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        if pdf_obj.stringWidth(candidate, font_name, font_size) <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word
    lines.append(current)

    if len(lines) <= max_lines:
        return lines

    trimmed = lines[:max_lines]
    suffix = "..."
    last = trimmed[-1]
    while last and pdf_obj.stringWidth(f"{last}{suffix}", font_name, font_size) > max_width:
        last = last[:-1]
    trimmed[-1] = f"{last.rstrip()}{suffix}" if last else suffix
    return trimmed


def render_week_timetable_pdf(username, monday, sunday, plans):
    if not PDF_EXPORT_AVAILABLE:
        raise RuntimeError("ReportLab is not installed.")

    days = [monday + timedelta(days=offset) for offset in range(7)]
    plans_by_day = {day_value: [] for day_value in days}
    for row in plans:
        plans_by_day.setdefault(row.date, []).append(row)
    max_slots = max((len(plans_by_day.get(day_value, [])) for day_value in days), default=0)
    max_slots = max(1, max_slots)

    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    page_width, page_height = A4

    margin_left = 22
    margin_right = 22
    margin_bottom = 20
    grid_header_height = 30
    row_height = 72
    table_width = page_width - margin_left - margin_right
    col_width = table_width / 7
    content_top = page_height - 95
    usable_height = content_top - margin_bottom - grid_header_height
    slots_per_page = max(1, int(usable_height // row_height))

    page_number = 0
    for start_slot in range(0, max_slots, slots_per_page):
        page_number += 1
        if page_number > 1:
            pdf.showPage()

        end_slot = min(max_slots, start_slot + slots_per_page)
        rows_on_page = end_slot - start_slot

        title_y = page_height - 38
        pdf.setFillColor(colors.black)
        pdf.setFont("Helvetica-Bold", 14)
        pdf.drawString(margin_left, title_y, "StudyPilot AI - Weekly Timetable")
        pdf.setFont("Helvetica", 9)
        pdf.drawString(margin_left, title_y - 14, f"Student: {username}")
        pdf.drawString(margin_left, title_y - 27, f"Week: {monday.isoformat()} to {sunday.isoformat()}")
        pdf.drawRightString(page_width - margin_right, title_y - 14, f"Slots {start_slot + 1}-{end_slot} / {max_slots}")

        legend_y = title_y - 40
        legend_items = [
            ("Pending", colors.HexColor("#e9f2fb")),
            ("Completed", colors.HexColor("#dff3e6")),
            ("Break", colors.HexColor("#f3f4f6")),
        ]
        legend_x = margin_left
        pdf.setFont("Helvetica", 8)
        for label, swatch in legend_items:
            pdf.setFillColor(swatch)
            pdf.rect(legend_x, legend_y - 6, 8, 8, stroke=1, fill=1)
            pdf.setFillColor(colors.black)
            pdf.drawString(legend_x + 12, legend_y - 5, label)
            legend_x += 62

        grid_top = legend_y - 12
        grid_bottom = grid_top - grid_header_height - (rows_on_page * row_height)

        pdf.setStrokeColor(colors.HexColor("#cbd6e2"))
        pdf.setLineWidth(0.8)
        pdf.setFillColor(colors.HexColor("#eff4fb"))
        pdf.rect(margin_left, grid_top - grid_header_height, table_width, grid_header_height, stroke=1, fill=1)
        pdf.rect(margin_left, grid_bottom, table_width, grid_header_height + (rows_on_page * row_height), stroke=1, fill=0)

        for day_index, day_value in enumerate(days):
            x = margin_left + (day_index * col_width)
            pdf.setStrokeColor(colors.HexColor("#cbd6e2"))
            pdf.line(x, grid_top, x, grid_bottom)
            pdf.setFillColor(colors.HexColor("#1f3b57"))
            pdf.setFont("Helvetica-Bold", 8.4)
            pdf.drawCentredString(x + (col_width / 2), grid_top - 11, day_value.strftime("%a"))
            pdf.setFont("Helvetica", 7.9)
            pdf.drawCentredString(x + (col_width / 2), grid_top - 22, day_value.strftime("%d %b"))
        pdf.line(margin_left + table_width, grid_top, margin_left + table_width, grid_bottom)

        for row_offset in range(rows_on_page + 1):
            y_value = grid_top - grid_header_height - (row_offset * row_height)
            pdf.setStrokeColor(colors.HexColor("#d7e0ea"))
            pdf.line(margin_left, y_value, margin_left + table_width, y_value)

        for row_offset in range(rows_on_page):
            slot_index = start_slot + row_offset
            cell_top = grid_top - grid_header_height - (row_offset * row_height)
            cell_bottom = cell_top - row_height
            for day_index, day_value in enumerate(days):
                day_rows = plans_by_day.get(day_value, [])
                if slot_index >= len(day_rows):
                    continue
                row = day_rows[slot_index]

                if row.is_break:
                    fill = colors.HexColor("#f3f4f6")
                    status = "Break"
                elif row.completed:
                    fill = colors.HexColor("#dff3e6")
                    status = "Done"
                else:
                    fill = colors.HexColor("#e9f2fb")
                    status = "Pending"

                x = margin_left + (day_index * col_width)
                pdf.setFillColor(fill)
                pdf.rect(x + 1, cell_bottom + 1, col_width - 2, row_height - 2, stroke=0, fill=1)

                text_left = x + 4
                text_width = col_width - 8
                text_y = cell_top - 10

                title = "Break" if row.is_break else str(row.title or "Task")
                title_lines = _wrap_text_lines(
                    pdf,
                    title,
                    text_width,
                    font_name="Helvetica-Bold",
                    font_size=7.6,
                    max_lines=2,
                )
                pdf.setFillColor(colors.black)
                pdf.setFont("Helvetica-Bold", 7.6)
                for line in title_lines:
                    pdf.drawString(text_left, text_y, line)
                    text_y -= 8

                if row.is_break:
                    meta = f"{float(row.duration):.2f}h"
                else:
                    subject_name = row.subject.name if row.subject else "General"
                    meta = f"{subject_name} | {float(row.duration):.2f}h"
                meta_lines = _wrap_text_lines(
                    pdf,
                    meta,
                    text_width,
                    font_name="Helvetica",
                    font_size=6.9,
                    max_lines=2,
                )
                pdf.setFont("Helvetica", 6.9)
                for line in meta_lines:
                    if text_y <= cell_bottom + 12:
                        break
                    pdf.drawString(text_left, text_y, line)
                    text_y -= 7

                pdf.setFont("Helvetica-Oblique", 6.8)
                pdf.drawString(text_left, cell_bottom + 4, status)

        if not plans:
            pdf.setFillColor(colors.HexColor("#6b7280"))
            pdf.setFont("Helvetica-Oblique", 10)
            pdf.drawCentredString(
                margin_left + (table_width / 2),
                grid_top - grid_header_height - (row_height / 2),
                "No study plan found for this week.",
            )

        pdf.setFillColor(colors.HexColor("#6b7280"))
        pdf.setFont("Helvetica", 8)
        pdf.drawRightString(page_width - margin_right, 10, f"Page {page_number}")

    pdf.save()
    buffer.seek(0)
    return buffer.getvalue()
