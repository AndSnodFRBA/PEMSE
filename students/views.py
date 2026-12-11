from django.conf import settings
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, logout, authenticate
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.http import HttpResponse, HttpResponseForbidden, Http404, JsonResponse
from django.utils import timezone
from django.db.models import Q
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.core.management import call_command
import hmac
import os
import uuid

from .models import (
    Student, PaymentRecord, Announcement, PaymentHistory,
    CognitiveExamRecord, PsychomotorSkillRecord, PatientContactRecord,
    StudentNotification, CourseCompletionRecord, WebhookLog,
    AEMT_FIELD_REQUIREMENTS,
)
from .forms import (
    StudentRegistrationForm, StudentLoginForm, ProfileForm, PaymentForm, StudentPatientContactForm,
)
from .emails import send_instructor_registration_notifications, send_registration_confirmation
from courses.models import CourseEnrollment
from documents.models import StudentDocument, DocumentType
from handbook.models import HandbookChapter
from instructor.models import AttendanceRecord, StudentAttendance
from schedule.models import CalendarEvent


def landing_view(request):
    if request.user.is_authenticated:
        if request.user.is_instructor:
            return redirect('instructor_dashboard')
        if request.user.is_office_staff:
            return redirect('staff_dashboard')
        return redirect('dashboard')
    return render(request, 'landing.html')


def login_view(request):
    if request.user.is_authenticated:
        if request.user.is_office_staff:
            return redirect('staff_dashboard')
        if request.user.is_instructor:
            return redirect('instructor_dashboard')
        return redirect('dashboard')
    form = StudentLoginForm(request, data=request.POST or None)
    if request.method == 'POST' and form.is_valid():
        user = form.get_user()
        login(request, user)
        next_url = request.GET.get('next')
        if next_url:
            return redirect(next_url)
        if user.is_office_staff:
            return redirect('staff_dashboard')
        if user.is_instructor:
            return redirect('instructor_dashboard')
        return redirect('dashboard')
    return render(request, 'students/login.html', {'form': form})


def register_view(request):
    if request.user.is_authenticated:
        return redirect('dashboard')
    return render(request, 'students/register_closed.html')


def register_with_invite(request, token):
    """Registration view pre-filled from a staff invitation link."""
    from staff.models import StudentInvitation
    try:
        invitation = StudentInvitation.objects.get(token=token)
    except StudentInvitation.DoesNotExist:
        messages.error(request, 'This invitation link is invalid.')
        return redirect('register')

    if not invitation.is_valid:
        messages.error(request, 'This invitation link has expired or has already been used.')
        return redirect('register')

    if request.user.is_authenticated:
        return redirect('dashboard')

    initial = {'email': invitation.email}
    form = StudentRegistrationForm(request.POST or None, initial=initial)

    if request.method == 'POST' and form.is_valid():
        student = form.save()
        if invitation.course:
            CourseEnrollment.objects.get_or_create(student=student, defaults={'course': invitation.course})
        invitation.used    = True
        invitation.used_at = timezone.now()
        invitation.save()
        login(request, student, backend='students.backends.EmailBackend')
        messages.success(request, f'Welcome, {student.first_name}! Complete your enrollment below.')
        return redirect('dashboard')

    return render(request, 'students/register.html', {
        'form': form,
        'invite_email': invitation.email,
        'invite_course': invitation.course,
    })


def logout_view(request):
    logout(request)
    return redirect('login')


STUDENT_INTRO_TIPS = [
    {'icon': 'bi-list-check', 'title': 'Finish enrolling',
     'text': 'The checklist above covers registration, handbook, documents, and your payment contract.'},
    {'icon': 'bi-mortarboard', 'title': 'Track your grades',
     'text': '"Grades" shows quiz, exam, and participation scores as your instructor enters them.'},
    {'icon': 'bi-clipboard2-pulse', 'title': 'Log clinical hours',
     'text': '"Clinical Rotations" is where you record rotation hours, patient contacts, and preceptor evaluations.'},
    {'icon': 'bi-calendar3', 'title': 'Stay on schedule',
     'text': '"Calendar" shows class sessions and deadlines — subscribe from your phone via the link on that page.'},
]


@login_required
def dashboard_view(request):
    if request.user.is_office_staff:
        return redirect('staff_dashboard')
    if request.user.is_instructor:
        return redirect('instructor_dashboard')

    student = request.user
    enrollment = CourseEnrollment.objects.filter(student=student).first()
    docs = StudentDocument.objects.filter(student=student).select_related('doc_type')
    doc_types = DocumentType.objects.all()
    now = timezone.now()
    announcements = Announcement.objects.filter(
        is_active=True,
    ).filter(
        Q(publish_at__isnull=True) | Q(publish_at__lte=now)  # published already (blank = publish immediately)
    ).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gte=now)  # not expired
    ).filter(
        Q(course__isnull=True) | Q(course__in=student.calendar_courses)  # all students or this course
    ).order_by('-publish_at')[:6]
    chapters = HandbookChapter.objects.filter(is_active=True).count()

    # Checklist items
    tasks = [
        {
            'label': 'Complete registration form',
            'done': student.reg_submitted,
            'url': '/register/form/',
            'icon': 'file-text',
        },
        {
            'label': 'Sign student handbook',
            'done': student.handbook_signed,
            'url': '/handbook/',
            'icon': 'book-open',
        },
        {
            'label': 'Upload required documents',
            'done': docs.filter(doc_type__required=True).count() >= 3,
            'url': '/documents/',
            'icon': 'upload-cloud',
        },
        {
            'label': 'Sign payment contract',
            'done': student.contract_signed,
            'url': '/register/form/#payment',
            'icon': 'pen-tool',
        },
    ]
    done_count = sum(1 for t in tasks if t['done'])

    if not student.reg_submitted:
        next_action = {'label': 'Complete your registration form', 'url': '/register/form/', 'icon': 'bi-file-earmark-text'}
    elif not student.handbook_signed:
        next_action = {'label': 'Sign the student handbook', 'url': '/handbook/', 'icon': 'bi-book-fill'}
    elif docs.filter(doc_type__required=True).count() < 3:
        next_action = {'label': 'Upload your required documents', 'url': '/documents/', 'icon': 'bi-upload'}
    elif not student.contract_signed:
        next_action = {'label': 'Sign your payment contract', 'url': '/register/form/#payment', 'icon': 'bi-pen-fill'}
    else:
        next_action = None

    # Clinical rotations summary (no scores shown to student)
    from evaluations.models import ClinicalRotation, PreceptorEvaluation
    rotations = ClinicalRotation.objects.filter(student=student)
    pending_preceptor_evals = PreceptorEvaluation.objects.filter(
        rotation__student=student, status=PreceptorEvaluation.Status.PENDING
    ).count()

    progress = _build_progress_summary(student, enrollment)
    upcoming_deadlines = _build_upcoming_deadlines(student)
    next_class = CalendarEvent.next_session(student.calendar_courses)

    from grades.models import GradeBook
    gb = GradeBook.objects.filter(student=student, course=enrollment.course).first() if enrollment else None

    certificate_available = False
    if enrollment and gb:
        completion_record = CourseCompletionRecord.objects.filter(student=student, course=enrollment.course).first()
        if completion_record:
            from grades.views import certificate_requirements_checklist
            _, certificate_available = certificate_requirements_checklist(student, enrollment, gb, completion_record)

    return render(request, 'students/dashboard.html', {
        'student':                student,
        'enrollment':             enrollment,
        'docs':                   docs,
        'doc_types':              doc_types,
        'announcements':          announcements,
        'tasks':                  tasks,
        'done_count':             done_count,
        'next_action':            next_action,
        'total_tasks':            len(tasks),
        'rotation_count':         rotations.count(),
        'pending_preceptor_evals': pending_preceptor_evals,
        'progress':               progress,
        'upcoming_deadlines':     upcoming_deadlines,
        'next_class':             next_class,
        'gb':                     gb,
        'certificate_available':  certificate_available,
        'intro_tips':             STUDENT_INTRO_TIPS,
    })


def _build_upcoming_deadlines(student):
    """Next 5 upcoming quiz/exam/due-date CalendarEvents across the student's courses, with a countdown label."""
    today = timezone.now().date()
    events = CalendarEvent.objects.filter(
        course__in=student.calendar_courses,
        event_type__in=[CalendarEvent.EventType.QUIZ, CalendarEvent.EventType.EXAM, CalendarEvent.EventType.DUE_DATE],
        date__gte=today,
    ).order_by('date')[:5]

    deadlines = []
    for event in events:
        days = (event.date - today).days
        if days == 0:
            countdown = 'Due today'
        elif days == 1:
            countdown = 'Due tomorrow'
        else:
            countdown = f'Due in {days} days'

        if days <= 1:
            color = 'red'
        elif days <= 7:
            color = 'yellow'
        else:
            color = 'blue'

        deadlines.append({'event': event, 'countdown': countdown, 'color': color})
    return deadlines


def _pct(value, total):
    if not total:
        return 0
    return min(100, round(value / total * 100))


def _build_progress_summary(student, enrollment):
    """Compute the dashboard's attendance/contacts/skills/exams progress bars."""
    attendance_entries = StudentAttendance.objects.filter(
        student=student, status__in=['present', 'late', 'makeup'],
    ).select_related('session')
    sessions_attended = attendance_entries.count()
    total_sessions = AttendanceRecord.objects.filter(course__in=student.calendar_courses).count()
    attendance_pct = round((sessions_attended / total_sessions * 100) if total_sessions else 0)

    is_aemt_course = enrollment and enrollment.course.licensure == 'AEMT'
    contacts_required = AEMT_FIELD_REQUIREMENTS['contacts'] if is_aemt_course else 5
    # Only verified contacts count — a student's own unverified submissions don't
    # move this bar until staff/instructor sign off.
    patient_contacts = PatientContactRecord.objects.filter(student=student, verified=True).count()
    patient_contacts_pending = PatientContactRecord.objects.filter(student=student, verified=False).count()

    skills_passed = PsychomotorSkillRecord.objects.filter(
        student=student, passed=True,
    ).values('skill_name').distinct().count()
    skills_attempted = PsychomotorSkillRecord.objects.filter(
        student=student,
    ).values('skill_name').distinct().count()

    exams_passed = CognitiveExamRecord.objects.filter(student=student, passed=True).count()
    exams_total = CognitiveExamRecord.objects.filter(student=student).values('exam_name').distinct().count()

    return [
        {
            'label': 'Attendance',
            'value': sessions_attended,
            'display': f'{sessions_attended} of {total_sessions} sessions ({attendance_pct}%)',
            'pct': attendance_pct,
        },
        {
            'label': 'Patient contacts',
            'value': patient_contacts,
            'display': (
                f'{patient_contacts} of {contacts_required} required'
                + (f' ({patient_contacts_pending} pending verification)' if patient_contacts_pending else '')
            ),
            'pct': _pct(patient_contacts, contacts_required),
        },
        {
            'label': 'Skills completed',
            'value': skills_passed,
            'display': f'{skills_passed} skills passed',
            'pct': _pct(skills_passed, skills_attempted),
        },
        {
            'label': 'Exams',
            'value': exams_passed,
            'display': f'{exams_passed} of {exams_total} passed',
            'pct': _pct(exams_passed, exams_total),
        },
    ]


@login_required
@require_POST
def dismiss_dashboard_intro(request):
    from django.utils.http import url_has_allowed_host_and_scheme

    request.user.dashboard_intro_dismissed = True
    request.user.save(update_fields=['dashboard_intro_dismissed'])

    next_url = request.POST.get('next') or '/dashboard/'
    if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        next_url = '/dashboard/'
    return redirect(next_url)


@login_required
def profile_view(request):
    student = request.user
    if request.method == 'POST' and student.registration_locked:
        messages.error(request, 'Your registration has been locked by staff and cannot be edited. Contact the office if you need a change.')
        return redirect('profile')
    form = ProfileForm(request.POST or None, request.FILES or None, instance=student)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Profile updated successfully.')
        return redirect('profile')
    return render(request, 'students/profile.html', {'form': form, 'registration_locked': student.registration_locked})


@login_required
def patient_contact_log(request):
    student = request.user
    contacts = PatientContactRecord.objects.filter(student=student).select_related(
        'course', 'verified_by'
    ).order_by('-contact_date')
    enrollment = CourseEnrollment.objects.filter(student=student).first()
    is_aemt = bool(enrollment and enrollment.course.licensure == 'AEMT')

    return render(request, 'students/patient_contacts.html', {
        'contacts': contacts,
        'is_aemt':  is_aemt,
        'verified_count': contacts.filter(verified=True).count(),
        'pending_count':  contacts.filter(verified=False).count(),
    })


@login_required
def add_patient_contact(request):
    student    = request.user
    enrollment = CourseEnrollment.objects.filter(student=student).first()
    is_aemt    = bool(enrollment and enrollment.course.licensure == 'AEMT')

    form = StudentPatientContactForm(request.POST or None, request.FILES or None)
    if request.method == 'POST' and form.is_valid():
        contact              = form.save(commit=False)
        contact.student      = student
        contact.course       = enrollment.course if enrollment else None
        contact.submitted_by = student
        contact.verified     = False
        contact.save()
        messages.success(
            request,
            'Patient contact logged — it will count toward your requirements once a '
            'staff member or instructor verifies it.',
        )
        return redirect('patient_contact_log')

    return render(request, 'students/patient_contact_add.html', {'form': form, 'is_aemt': is_aemt})


@login_required
def notifications_view(request):
    from itertools import groupby

    today = timezone.now().date()
    yesterday = today - timezone.timedelta(days=1)
    week_ago = today - timezone.timedelta(days=7)

    notifs = StudentNotification.objects.filter(student=request.user)

    def bucket(n):
        d = n.created_at.date()
        if d == today:
            return 'Today'
        if d == yesterday:
            return 'Yesterday'
        if d >= week_ago:
            return 'This week'
        return 'Older'

    groups = []
    for label, items in groupby(notifs, key=bucket):
        groups.append((label, list(items)))

    return render(request, 'students/notifications.html', {'groups': groups})


@login_required
def mark_notification_read(request, notif_id):
    notif = get_object_or_404(StudentNotification, pk=notif_id, student=request.user)
    notif.is_read = True
    notif.save(update_fields=['is_read'])
    if notif.link:
        return redirect(notif.link)
    return redirect('notifications')


@login_required
def mark_all_notifications_read(request):
    StudentNotification.objects.filter(student=request.user, is_read=False).update(is_read=True)
    return redirect('notifications')


@login_required
def delete_notification(request, notif_id):
    if request.method == 'POST':
        StudentNotification.objects.filter(pk=notif_id, student=request.user).delete()
    return redirect('notifications')


@login_required
def calendar_view(request):
    from schedule.models import CalendarEvent

    student = request.user
    events = CalendarEvent.objects.filter(
        course__in=student.calendar_courses
    ).select_related('course').order_by('date', 'start_time')

    today = timezone.now().date()
    return render(request, 'students/calendar.html', {
        'upcoming_events': [e for e in events if e.date >= today],
        'past_events':     [e for e in events if e.date < today],
        'feed_token':      student.calendar_token,
        'feed_courses':    student.calendar_courses.order_by('option_number'),
        'has_course':      student.calendar_courses.exists(),
    })


@login_required
def registration_form_view(request):
    """Multi-step registration form with payment contract."""
    from courses.models import Course
    student = request.user
    enrollment = CourseEnrollment.objects.filter(student=student).first()
    payment, _ = PaymentRecord.objects.get_or_create(student=student)
    # Full courses still show (disabled, "Course Full") rather than disappearing —
    # registration_open excludes them entirely, so filter on close-date only here.
    today = timezone.now().date()
    courses = [
        c for c in Course.objects.filter(is_active=True)
        if not (c.registration_close_date and today > c.registration_close_date)
    ]

    pay_form = PaymentForm(request.POST or None, instance=payment)

    if request.method == 'POST':
        action = request.POST.get('action')

        # Personal info is saved via the profile URL — but guard against direct POSTs
        if student.registration_locked and action not in ('save_payment', 'sign_contract', 'submit_registration'):
            messages.error(request, 'Your registration is locked. Contact the office to make changes.')
            return redirect('registration_form')

        if action == 'save_payment' and pay_form.is_valid():
            pay_form.save()
            messages.success(request, 'Payment information saved.')

        elif action == 'sign_contract':
            sig_name = request.POST.get('sig_name', '').strip()
            if not sig_name or len(sig_name) < 500:
                messages.error(request, 'Please draw your signature before signing.')
            elif not enrollment:
                messages.error(request, 'Please select a course before signing.')
            else:
                student.contract_signed = True
                student.contract_sig_name = sig_name
                student.contract_signed_at = timezone.now()
                student.save(update_fields=['contract_signed', 'contract_sig_name', 'contract_signed_at'])
                messages.success(request, 'Payment contract signed successfully.')

        elif action == 'submit_registration':
            missing = [f for f in ('first_name', 'last_name', 'phone', 'address', 'city', 'state', 'zip_code')
                       if not getattr(student, f, '').strip()]
            if not student.date_of_birth:
                missing.append('date_of_birth')
            if missing:
                messages.error(request, 'Please complete all required personal information fields (name, phone, address, date of birth) before submitting.')
            elif not enrollment:
                messages.error(request, 'Please select a course first.')
            elif enrollment.course.includes_shirt and not enrollment.shirt_size:
                messages.error(request, 'Please select your polo shirt size.')
            elif not payment.method or not payment.pay_option:
                messages.error(request, 'Please choose a payment method and payment option, then save your payment information.')
            elif payment.method == PaymentRecord.Method.CHECK and not payment.check_number.strip():
                messages.error(request, 'Please enter your check number.')
            elif payment.method == PaymentRecord.Method.DEPT and not all(
                    getattr(payment, f).strip() for f in
                    ('dept_name', 'dept_address', 'dept_contact', 'dept_phone', 'dept_email')):
                messages.error(request, 'Please complete all department payment fields (name, address, contact, phone, email).')
            elif not student.contract_signed:
                messages.error(request, 'Please sign the payment contract first.')
            else:
                conf_prefix = settings.AGENCY_SHORT_NAME.replace(' ', '')
                conf = f'{conf_prefix}-{timezone.now().year}-{str(uuid.uuid4())[:8].upper()}'
                student.reg_submitted = True
                student.reg_submitted_at = timezone.now()
                student.reg_conf_number = conf
                student.save(update_fields=['reg_submitted', 'reg_submitted_at', 'reg_conf_number'])
                messages.success(request, f'Registration submitted! Confirmation: {conf}')
                send_registration_confirmation(student, enrollment, conf)
                send_instructor_registration_notifications(student, enrollment, conf)
                return redirect('dashboard')

        return redirect('registration_form')

    return render(request, 'students/registration_form.html', {
        'student':             student,
        'enrollment':          enrollment,
        'pay_form':            pay_form,
        'payment':             payment,
        'courses':             courses,
        'registration_locked': student.registration_locked,
    })


@login_required
def registration_pdf_view(request, student_id=None):
    if student_id:
        # Staff accessing any student's PDF
        if not request.user.is_office_staff:
            return HttpResponseForbidden()
        student = get_object_or_404(Student, pk=student_id)
    else:
        # Student accessing their own PDF
        student = request.user
    from .pdf import generate_registration_pdf
    from .pdf_utils import watermark_if_demo
    pdf_bytes = watermark_if_demo(generate_registration_pdf(student))
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    safe_name = student.get_full_name().replace(' ', '_')
    file_prefix = settings.AGENCY_SHORT_NAME.replace(' ', '')
    response['Content-Disposition'] = f'inline; filename="{file_prefix}_Registration_{safe_name}.pdf"'
    return response


@login_required
def completion_certificate_pdf(request, student_id=None):
    if student_id:
        if not request.user.is_office_staff:
            return HttpResponseForbidden()
        student = get_object_or_404(Student, pk=student_id)
        error_redirect = 'staff_student_detail'
        error_args = [student_id]
    else:
        student = request.user
        error_redirect = 'dashboard'
        error_args = []

    from courses.models import CourseEnrollment
    from grades.models import GradeBook
    from grades.views import certificate_requirements_checklist
    enrollment = CourseEnrollment.objects.filter(student=student).select_related('course').first()
    gradebook = GradeBook.objects.filter(student=student, course=enrollment.course).first() if enrollment else None
    completion_record = CourseCompletionRecord.objects.filter(
        student=student, course=enrollment.course
    ).first() if enrollment else None

    all_met = False
    if enrollment and gradebook and completion_record:
        _, all_met = certificate_requirements_checklist(student, enrollment, gradebook, completion_record)

    if not all_met:
        messages.error(request, 'This student has not yet met all course completion requirements.')
        return redirect(error_redirect, *error_args)

    from students.certificate_pdf import generate_completion_certificate
    from .pdf_utils import watermark_if_demo
    pdf_bytes = watermark_if_demo(generate_completion_certificate(student, enrollment, gradebook, completion_record))
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    safe_name = student.get_full_name().replace(' ', '_')
    file_prefix = settings.AGENCY_SHORT_NAME.replace(' ', '')
    response['Content-Disposition'] = f'inline; filename="{file_prefix}_Certificate_{safe_name}.pdf"'
    return response


DAILY_TASK_COMMANDS = [
    ('backup_database', {'trigger': 'scheduled'}),
    ('archive_completed_courses', {}),
    ('send_deadline_notifications', {}),
    ('check_retention_flags', {}),
    ('sync_instructor_license_events', {}),
    ('check_late_fees', {}),
]


@csrf_exempt
@require_POST
def daily_tasks_webhook(request):
    secret = os.environ.get('WEBHOOK_SECRET', '')
    provided = request.headers.get('X-Webhook-Secret', '')
    if not secret or not hmac.compare_digest(secret, provided):
        return JsonResponse({'error': 'unauthorized'}, status=403)

    if settings.DEMO_MODE:
        return JsonResponse({'success': True, 'results': {}, 'note': 'Skipped — DEMO_MODE is active.'})

    import io
    results = {}
    success = True
    for command_name, kwargs in DAILY_TASK_COMMANDS:
        out = io.StringIO()
        try:
            call_command(command_name, stdout=out, **kwargs)
            results[command_name] = out.getvalue().strip() or 'ok'
        except Exception as exc:
            results[command_name] = f'error: {exc}'
            success = False

    WebhookLog.objects.create(results=results, success=success)
    return JsonResponse({'success': success, 'results': results})


SANDBOX_ROLES = [
    {
        'role': 'Staff',
        'email': 'director@emstrainingportal.com',
        'password': 'demo1234',
        'description': 'Manage students, review documents, enter grades, post announcements',
        'icon': '🏢',
        'color': '#38bdf8',
        'next_name': 'staff_dashboard',
    },
    {
        'role': 'Instructor',
        'email': 'instructor@emstrainingportal.com',
        'password': 'demo1234',
        'description': 'Take attendance, log hours, view student roster and progress',
        'icon': '📋',
        'color': '#a78bfa',
        'next_name': 'instructor_dashboard',
    },
    {
        'role': 'Student',
        'email': 'james.anderson@emstrainingportal.com',
        'password': 'demo1234',
        'description': 'View dashboard, grades, calendar, documents, and evaluations',
        'icon': '🎓',
        'color': '#34d399',
        'next_name': 'dashboard',
    },
    {
        'role': 'Student (at risk)',
        'email': 'michael.brown@emstrainingportal.com',
        'password': 'demo1234',
        'description': 'Student with failing grades — see how the at-risk alert system works',
        'icon': '⚠️',
        'color': '#fb923c',
        'next_name': 'dashboard',
    },
]


def sandbox_entry(request):
    if not settings.DEMO_MODE:
        raise Http404
    return render(request, 'students/sandbox_entry.html', {'roles': SANDBOX_ROLES})


@require_POST
def sandbox_login(request):
    if not settings.DEMO_MODE:
        raise Http404
    from django.utils.http import url_has_allowed_host_and_scheme

    email = request.POST.get('email')
    password = request.POST.get('password')
    next_url = request.POST.get('next') or '/dashboard/'
    if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        next_url = '/dashboard/'
    user = authenticate(request, username=email, password=password)
    if user is not None:
        login(request, user, backend='students.backends.EmailBackend')
        return redirect(next_url)
    messages.error(request, 'Sandbox login failed.')
    return redirect('sandbox_entry')


@login_required
def student_help(request):
    return render(request, 'students/help.html', {})
