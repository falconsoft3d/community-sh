"""Odoo instance management."""
import re

from ..models import Instance
from ..services import DockerService

from django.views.generic import ListView, CreateView, DetailView
from django.urls import reverse_lazy
from django.shortcuts import get_object_or_404, redirect, render
from django.http import HttpResponseRedirect, JsonResponse
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.views.decorators.http import require_POST
from ..ai_models import AIAttachment
from ..task_models import Task
from ..tasks import enqueue
from ..permissions import (
    can_manage,
    domain_in_use,
    get_instance_for_user,
    is_client,
    instances_for,
    projects_for,
    superuser_required,
    validate_domain,
    validate_resource_name,
)
from ..reauth import recent_auth_required


@login_required
def dashboard(request):
    """The most important figures of the platform (all of it for an administrator), each one linked to its page."""
    from ..services.dashboard import dashboard_lists, platform_kpis
    return render(request, 'orchestrator/dashboard.html', {'groups': platform_kpis(request.user), **dashboard_lists(request.user)})


# Web Views
class InstanceListView(LoginRequiredMixin, ListView):
    model = Instance
    ordering = ['-created_at']
    paginate_by = 20

    def get_queryset(self):
        queryset = instances_for(self.request.user).select_related('project', 'server').order_by(*self.ordering)
        if self.request.GET.get('project'):
            queryset = queryset.filter(project_id=self.request.GET['project'])
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['projects'] = projects_for(self.request.user)
        context['selected_project'] = self.request.GET.get('project', '')
        if context.get('page_obj'):
            from ..pagination import with_links
            with_links(self.request, context['page_obj'])
        for instance in context['object_list']:
            instance.can_manage = can_manage(self.request.user, instance)
        return context


class InstanceCreateView(LoginRequiredMixin, CreateView):
    model = Instance
    from ..forms import InstanceForm
    form_class = InstanceForm
    
    def dispatch(self, request, *args, **kwargs):
        if is_client(request.user):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)
    
    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs
    
    def get_initial(self):
        # "Nueva instancia" from a project page preselects that project
        initial = super().get_initial()
        if self.request.GET.get('project'):
            initial['project'] = self.request.GET['project']
        return initial
    
    def get_success_url(self):
        return reverse_lazy('instance-detail', args=[self.object.pk])
    
    def form_valid(self, form):
        form.instance.origin = 'manual'
        form.instance.owner = self.request.user
        response = super().form_valid(form)
        
        # The worker creates the instance's GitHub branch, deploys it and notifies
        # ... and then creates its database, in the language of the panel
        from django.utils.translation import get_language
        lang = 'en_US' if (get_language() or '').startswith('en') else 'es_ES'
        enqueue(Task.Kind.DEPLOY, self.object, self.request.user, create_branch=True, notify=True, created=True, lang=lang)
        messages.info(self.request, 'Instancia creada. El despliegue y su base de datos están en cola y pueden tardar unos minutos.')
        return response


def sync_admin_login(instance, service=None):
    """
    The administrator's login shown in the instance page, read again from its Odoo database: changed inside Odoo
    (e.g. admin -> an email), the kept one is no longer the one to sign in with. Saved when it differs.
    """
    if not instance.admin_password or instance.status != 'running':
        return instance.admin_login
    try:
        login = (service or DockerService(instance)).current_admin_login(instance)
    except Exception:
        login = ''
    if isinstance(login, str) and login and login != instance.admin_login:
        instance.admin_login = login
        instance.save(update_fields=['admin_login'])
    return instance.admin_login


class InstanceDetailView(LoginRequiredMixin, DetailView):
    model = Instance

    def get_queryset(self):
        return instances_for(self.request.user)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        service = DockerService(self.object)
        context['logs'] = service.get_logs(self.object)
        
        # Add backups to context
        from ..backup_models import Backup
        context['backups'] = Backup.objects.filter(instance=self.object).order_by('-created_at')
        context['can_manage'] = can_manage(self.request.user, self.object)
        if context['can_manage']:
            sync_admin_login(self.object, service)
        from ..services.ai import get_ai_config
        context['ai_enabled'] = context['can_manage'] and get_ai_config() is not None
        context['tasks'] = list(self.object.tasks.all()[:5])
        if context['can_manage']:
            from ..permissions import managed_projects_for
            context['move_projects'] = managed_projects_for(self.request.user).order_by('name')
            from ..services.offsite import offsite_config
            context['offsite_enabled'] = offsite_config() is not None
            context['refresh_sources'] = refresh_sources(self.request.user, self.object)
            from .webhooks import hook_url
            context['webhook_url'] = hook_url(self.object)
            context['auto_update_choices'] = Instance.AutoUpdate.choices
            from ..instance_env import instance_environment
            context['env_keys'] = sorted(instance_environment(self.object))
        if self.request.user.is_superuser:
            context['server_targets'] = server_targets(self.object)
        from ..services.domains import certificate_problem
        context['certificate_problem'] = certificate_problem(self.object)
        from ..services.odoo_migration import MIN_TARGET_VERSION, STEP_LABELS, STEPS
        context['migration_steps'] = [(step, STEP_LABELS[step]) for step in STEPS]
        context['migration_supported'] = int(float(self.object.odoo_version)) >= MIN_TARGET_VERSION
        context['migration_min_version'] = MIN_TARGET_VERSION
        context['last_migration'] = self.object.tasks.filter(kind=Task.Kind.ODOO_MIGRATION).first()
        context['has_active_tasks'] = any(task.is_active for task in context['tasks'])
        
        return context


@login_required
@require_POST
def instance_deploy(request, pk):
    from ..audit import record
    from ..permissions import require
    instance = get_instance_for_user(request.user, pk)
    require(request.user, instance, 'operate')
    if request.method == 'POST':
        record(request, 'instance_deploy', instance.name)
    enqueue(Task.Kind.DEPLOY, instance, request.user)
    messages.info(request, 'Despliegue en cola')
    return HttpResponseRedirect(reverse_lazy('instance-detail', args=[pk]))


@login_required
def instance_tasks_api(request, pk):
    """Recent tasks of an instance, polled by the detail page while any is active."""
    instance = get_instance_for_user(request.user, pk)
    tasks = [
        {
            'id': task.id,
            'kind': task.get_kind_display(),
            'status': task.status,
            'status_display': task.get_status_display(),
            'result': task.result,
            'progress': task.bar_percent,
            'step': task.step,
            'created_at': task.created_at.isoformat(),
        }
        for task in instance.tasks.all()[:5]
    ]
    return JsonResponse({
        'status': instance.status,
        'active': any(t['status'] in (Task.Status.PENDING, Task.Status.RUNNING) for t in tasks),
        'tasks': tasks,
    })


@login_required
def instance_stop(request, pk):
    from ..audit import record
    from ..permissions import require
    instance = get_instance_for_user(request.user, pk)
    require(request.user, instance, 'operate')
    if request.method == 'POST':
        record(request, 'instance_stop', instance.name)
    if request.method == 'POST':
        service = DockerService(instance)
        service.stop_instance(instance)
    return HttpResponseRedirect(reverse_lazy('instance-detail', args=[pk]))


@login_required
def instance_restart(request, pk):
    from ..audit import record
    from ..permissions import require
    instance = get_instance_for_user(request.user, pk)
    require(request.user, instance, 'operate')
    if request.method == 'POST':
        record(request, 'instance_restart', instance.name)
    if request.method == 'POST':
        service = DockerService(instance)
        service.restart_instance(instance)
    return HttpResponseRedirect(reverse_lazy('instance-detail', args=[pk]))


@login_required
def instance_logs_api(request, pk):
    from ..permissions import require
    instance = get_instance_for_user(request.user, pk)
    require(request.user, instance, 'logs')
    service = DockerService(instance)
    logs = service.get_logs(instance, lines=200)
    return JsonResponse({'logs': logs})


@login_required
def instance_stats_api(request, pk):
    """Indicators tab: database/filestore sizes, Odoo figures, containers (cached 5 min; ?refresh=1 recomputes)."""
    from ..permissions import require
    from ..services.instance_stats import collect_instance_stats
    instance = get_instance_for_user(request.user, pk)
    require(request.user, instance, 'logs')
    try:
        data = collect_instance_stats(instance, refresh=request.GET.get('refresh') == '1')
    except Exception as e:  # Docker unreachable, etc.
        return JsonResponse({'error': str(e)[:300]}, status=503)
    return JsonResponse(data)


@login_required
def instance_console_exec(request, pk):
    """Execute commands in the container console"""
    instance = get_instance_for_user(request.user, pk, manage=True)
    
    if request.method == 'POST':
        import json
        data = json.loads(request.body)
        command = data.get('command', '')
        
        if not command:
            return JsonResponse({'error': 'No command provided'}, status=400)
        
        try:
            service = DockerService(instance)
            from ..services.docker_service import PIP_INSTALL
            if PIP_INSTALL.match(command):
                ok, output = service.pip_install(instance, command)
                if ok:
                    output += ('\n✓ Instalado en /var/lib/odoo/.local (volumen de datos): se conserva al redesplegar. '
                               'Reinicia la instancia (Restart) para que Odoo lo cargue.')
                return JsonResponse({'output': output, 'success': ok})
            output = service.execute_command(instance, command)
            return JsonResponse({'output': output, 'success': True})
        except Exception as e:
            return JsonResponse({'output': str(e), 'success': False, 'error': str(e)})
    
    return JsonResponse({'error': 'Method not allowed'}, status=405)


@login_required
def instance_install_requirements(request, pk):
    """Install Python packages from requirements.txt file"""
    instance = get_instance_for_user(request.user, pk, manage=True)
    
    if request.method == 'POST':
        requirements_file = request.FILES.get('requirements')
        
        if not requirements_file:
            return JsonResponse({'error': 'No requirements file provided'}, status=400)
        
        try:
            # Read file content
            content = requirements_file.read().decode('utf-8')
            lines = content.strip().split('\n')
            
            # Filter out empty lines and comments
            packages = [line.strip() for line in lines if line.strip() and not line.strip().startswith('#')]
            
            if not packages:
                return JsonResponse({'error': 'No packages found in requirements file'}, status=400)
            
            # Install packages one by one and collect output
            service = DockerService(instance)
            outputs = []
            
            outputs.append(f"📦 Instalando {len(packages)} paquete(s)...\n")
            
            for package in packages:
                outputs.append(f"\n→ Instalando {package}...")
                
                # Try pip3 first, then pip
                for pip_cmd in ['pip3', 'pip']:
                    ok, output = service.pip_install(instance, f"{pip_cmd} install {package}")
                    if ok:
                        outputs.append(f"  ✓ {package} instalado correctamente")
                        break
                else:
                    outputs.append(f"  ✗ Error instalando {package}")
                    outputs.append(f"  {output[-500:]}")
            
            outputs.append("\n✓ Proceso de instalación completado: los paquetes quedan en el volumen de datos y se "
                           "conservan al redesplegar. Reinicia la instancia (Restart) para que Odoo los cargue.")
            
            return JsonResponse({
                'success': True, 
                'output': '\n'.join(outputs)
            })
            
        except Exception as e:
            return JsonResponse({
                'success': False, 
                'error': f'Error procesando requirements: {str(e)}'
            })
    
    return JsonResponse({'error': 'Method not allowed'}, status=405)


@login_required
def instance_configure_domain(request, pk):
    """Configure custom domain for an instance"""
    instance = get_instance_for_user(request.user, pk, manage=True)
    
    if request.method == 'POST':
        domain = request.POST.get('domain', '').strip()
        
        if not domain:
            messages.error(request, 'El dominio es requerido')
            return redirect('instance-detail', pk=pk)
        
        domain = domain.lower()
        try:
            validate_domain(domain)
        except ValidationError:
            messages.error(request, 'Formato de dominio inválido')
            return redirect('instance-detail', pk=pk)
        if domain_in_use(domain, exclude_instance=instance):
            messages.error(request, f'El dominio {domain} ya está en uso')
            return redirect('instance-detail', pk=pk)
        
        instance.custom_domain = domain
        
        # Check if certificates exist for this domain
        import os
        from django.conf import settings
        
        # Check in production path
        cert_path = f'/opt/community-sh/letsencrypt/live/{domain}/fullchain.pem'
        key_path = f'/opt/community-sh/letsencrypt/live/{domain}/privkey.pem'
        
        # Check in local development path
        if not os.path.exists(cert_path):
            cert_path = os.path.join(settings.BASE_DIR, 'letsencrypt', 'live', domain, 'fullchain.pem')
            key_path = os.path.join(settings.BASE_DIR, 'letsencrypt', 'live', domain, 'privkey.pem')
        
        # If certificates exist, auto-configure SSL
        if os.path.exists(cert_path) and os.path.exists(key_path):
            instance.ssl_enabled = True
            instance.ssl_certificate_path = cert_path
            instance.ssl_key_path = key_path
            print(f"Auto-configured SSL for instance {instance.name} with existing certificates", flush=True)
        else:
            print(f"No certificates found for domain {domain} at {cert_path}", flush=True)
        
        instance.save()
        
        # Generate Traefik configuration for this instance
        from ..traefik_service import TraefikService
        success, msg = TraefikService.generate_instance_config(instance)
        
        if success:
            messages.success(request, f'✅ Dominio {domain} configurado correctamente')
        else:
            messages.warning(request, f'Dominio guardado pero error en Traefik: {msg}')
        
        return redirect('instance-detail', pk=pk)
    
    return redirect('instance-detail', pk=pk)


@login_required
def instance_generate_ssl(request, pk):
    """Generate SSL certificate for instance custom domain"""
    instance = get_instance_for_user(request.user, pk, manage=True)
    
    if request.method == 'POST':
        if not instance.custom_domain:
            messages.error(request, 'Primero debes configurar un dominio personalizado')
            return redirect('instance-detail', pk=pk)
        
        email = request.POST.get('email', '').strip()
        
        if not email:
            messages.error(request, 'El email es requerido')
            return redirect('instance-detail', pk=pk)
        
        try:
            from ..services import SSLService
            ssl_service = SSLService()
            
            # Generate SSL certificate
            success, message, cert_path, key_path = ssl_service.generate_certificate(
                instance.custom_domain, 
                email
            )
            
            if success:
                instance.ssl_enabled = True
                instance.ssl_certificate_path = cert_path
                instance.ssl_key_path = key_path
                instance.ssl_email = email
                instance.save()
                
                messages.success(request, f'✅ Certificado SSL generado correctamente para {instance.custom_domain}')
            else:
                messages.error(request, f'❌ Error al generar certificado: {message}')
                
        except Exception as e:
            messages.error(request, f'Error: {str(e)}')
        
        return redirect('instance-detail', pk=pk)
    
    return redirect('instance-detail', pk=pk)


@login_required
@require_POST
def instance_update_name(request, pk):
    """Rename an instance (its containers, network and workspace are moved by the worker)"""
    instance = get_instance_for_user(request.user, pk, manage=True)
    new_name = request.POST.get('name', '').strip().lower()
    
    if not new_name:
        messages.error(request, 'El nombre no puede estar vacío')
        return redirect('instance-detail', pk=pk)
    
    try:
        validate_resource_name(new_name)
    except ValidationError as e:
        messages.error(request, e.messages[0])
        return redirect('instance-detail', pk=pk)
    
    if new_name == instance.name:
        return redirect('instance-detail', pk=pk)
    
    if Instance.objects.filter(name=new_name).exclude(pk=pk).exists():
        messages.error(request, f'Ya existe una instancia con el nombre "{new_name}"')
        return redirect('instance-detail', pk=pk)
    
    enqueue(Task.Kind.RENAME, instance, request.user, new_name=new_name)
    from ..audit import record
    record(request, 'instance_renamed', instance.name, f'Nuevo nombre: {new_name}')
    messages.info(request, f'Renombrado a "{new_name}" en cola')
    return redirect('instance-detail', pk=pk)


@login_required
@require_POST
def instance_install_module(request, pk):
    """Upload a module ZIP: the worker adds it to the GitHub repo and redeploys"""
    instance = get_instance_for_user(request.user, pk, manage=True)
    module_file = request.FILES.get('module_file')
    
    if not module_file:
        messages.error(request, 'Debes seleccionar un archivo ZIP del módulo')
        return redirect('instance-detail', pk=pk)
    
    if not module_file.name.endswith('.zip'):
        messages.error(request, 'El archivo debe ser un ZIP')
        return redirect('instance-detail', pk=pk)
    
    if not instance.github_repo:
        messages.error(request, 'Esta instancia no tiene un repositorio de GitHub configurado')
        return redirect('instance-detail', pk=pk)
    
    # Keep the upload where the worker can read it; the task deletes it afterwards
    import os
    import uuid
    from django.conf import settings
    uploads_dir = os.path.join(settings.BASE_DIR, 'backups', 'uploads')
    os.makedirs(uploads_dir, exist_ok=True)
    file_path = os.path.join(uploads_dir, f'{uuid.uuid4().hex}.zip')
    with open(file_path, 'wb') as f:
        for chunk in module_file.chunks():
            f.write(chunk)
    
    enqueue(Task.Kind.INSTALL_MODULE, instance, request.user, file_path=file_path, label=module_file.name)
    messages.info(request, 'Instalación del módulo en cola. Se agregará al repositorio y se redesplegará.')
    return redirect('instance-detail', pk=pk)


@login_required
@recent_auth_required
def instance_delete(request, pk):
    instance = get_instance_for_user(request.user, pk, manage=True)
    if request.method == 'POST':
        from ..audit import record
        from ..tasks import destroy_instance
        record(request, 'instance_deleted', instance.name, f'Proyecto {instance.project.name if instance.project else "-"}')
        destroy_instance(instance, request.user)
        return redirect('instance-list')
    return redirect('instance-detail', pk=pk)


@login_required
def instance_duplicate(request, pk):
    instance = get_instance_for_user(request.user, pk, manage=True)
    
    if request.method != 'POST':
        return render(request, 'orchestrator/instance_duplicate.html', {'instance': instance})
    
    new_name = request.POST.get('new_name', '').strip().lower()
    
    if not new_name:
        messages.error(request, 'Debes proporcionar un nombre para la nueva instancia')
        return render(request, 'orchestrator/instance_duplicate.html', {'instance': instance})
    
    try:
        validate_resource_name(new_name)
    except ValidationError as e:
        messages.error(request, e.messages[0])
        return render(request, 'orchestrator/instance_duplicate.html', {'instance': instance})
    
    if Instance.objects.filter(name=new_name).exists():
        messages.error(request, f'Ya existe una instancia con el nombre "{new_name}"')
        return render(request, 'orchestrator/instance_duplicate.html', {'instance': instance})
    
    from ..quotas import quota_problem
    problem = quota_problem(instance.project, add_memory_mb=instance.memory_limit_mb or 1536)
    if problem:
        messages.error(request, problem)
        return redirect('instance-detail', pk=pk)
    enqueue(Task.Kind.DUPLICATE, instance, request.user, new_name=new_name, neutralize=request.POST.get('neutralize') == '1')
    messages.info(request, f'Duplicación como "{new_name}" en cola. La nueva instancia aparecerá en la lista al terminar.')
    return redirect('instance-detail', pk=pk)


def _ai_message_json(message):
    tools = []
    for call in message.tool_calls or []:
        try:
            import json
            arguments = json.loads(call['function'].get('arguments') or '{}')
        except ValueError:
            arguments = {}
        if call['function']['name'] == 'update_plan':
            continue  # shown as the plan card of the turn
        tools.append({'name': call['function']['name'], 'target': arguments.get('path') or arguments.get('module') or ''})
    content = message.content
    if message.role == 'user':
        # The tagged-modules context is for the model, not for the chat bubble
        content = content.split('\n\n[Módulos etiquetados]')[0]
    data = {'id': message.id, 'role': message.role, 'content': content, 'tools': tools,
            'created_at': message.created_at.isoformat()}
    if message.role == 'user':
        data['attachments'] = [{'name': a.name, 'size': a.size, 'type': a.content_type} for a in message.attachments.all()]
        data['plan'] = message.plan or []
    return data


def _ai_messages_json(instance, messages_list):
    """Serialize messages; the last assistant message of each turn carries its undo info."""
    from django.db.models import Count, Q
    from ..ai_models import AIFileChange
    turns = {row['turn_id']: row for row in AIFileChange.objects.filter(turn__instance=instance)
             .values('turn_id').annotate(files=Count('id'), pending=Count('id', filter=Q(reverted_at__isnull=True)))}
    last_of_turn = {}
    for message in messages_list:
        if message.role == 'assistant' and message.turn_id:
            last_of_turn[message.turn_id] = message.id
    data = []
    for message in messages_list:
        item = _ai_message_json(message)
        info = turns.get(message.turn_id)
        if info and last_of_turn.get(message.turn_id) == message.id:
            item['undo'] = {'turn': message.turn_id, 'files': info['files'], 'reverted': info['pending'] == 0}
        if message.role == 'assistant' and not (item['content'] or item['tools'] or item.get('undo')):
            continue  # only updated the plan
        data.append(item)
    return data


@login_required
@require_POST
def instance_ai_revert(request, pk, turn_id):
    """Undo the file changes of a turn (and of every later turn)."""
    from ..ai_models import AIMessage
    from ..services.ai_assistant import revert_turns
    instance = get_instance_for_user(request.user, pk, manage=True)
    turn = instance.ai_messages.filter(pk=turn_id, role=AIMessage.Role.USER).first()
    if turn is None:
        return JsonResponse({'error': 'Petición no encontrada'}, status=404)
    summary = revert_turns(instance, request.user, turn)
    return JsonResponse({'summary': summary, 'messages': _ai_messages_json(instance, list(instance.ai_messages.exclude(role='tool')))})


AI_MAX_FILES = 5
AI_MAX_FILE_BYTES = 20 * 1024 * 1024


def _ai_running_task(instance):
    return instance.tasks.filter(kind=Task.Kind.AI_CHAT, status__in=[Task.Status.PENDING, Task.Status.RUNNING]).first()


def _ai_conversation(instance):
    task = _ai_running_task(instance)
    messages_list = list(instance.ai_messages.exclude(role='tool').prefetch_related('attachments'))
    return {'messages': _ai_messages_json(instance, messages_list), 'running': task is not None,
            'turn': task.params.get('turn') if task else None}


@login_required
def instance_ai_chat(request, pk):
    """
    GET: the conversation and whether a request is still running. POST (JSON or multipart with
    files): store the message and queue it for the AI worker, which runs the tools step by step.
    """
    import json
    from ..services.ai import get_ai_config
    from ..services.ai_assistant import attachment_type, start_turn
    instance = get_instance_for_user(request.user, pk, manage=True)
    if get_ai_config() is None:
        return JsonResponse({'error': 'El asistente de IA no está configurado (Settings → IA)'}, status=400)
    if request.method == 'POST':
        if request.content_type == 'application/json':
            try:
                payload = json.loads(request.body or '{}')
            except ValueError:
                payload = {}
            modules = payload.get('modules') or []
        else:
            payload = request.POST
            try:
                modules = json.loads(payload.get('modules') or '[]')
            except ValueError:
                modules = []
        text = str(payload.get('message', '')).strip()
        modules = [str(m) for m in modules][:10]
        files = request.FILES.getlist('files')
        if not text and not files:
            return JsonResponse({'error': 'Escribe un mensaje'}, status=400)
        if len(files) > AI_MAX_FILES:
            return JsonResponse({'error': f'Adjunta como máximo {AI_MAX_FILES} archivos'}, status=400)
        for upload in files:
            if attachment_type(upload.name) is None:
                return JsonResponse({'error': f'Tipo de archivo no admitido: {upload.name} (PDF, imágenes o texto)'}, status=400)
            if upload.size > AI_MAX_FILE_BYTES:
                return JsonResponse({'error': f'{upload.name} supera los 20 MB'}, status=400)
        if _ai_running_task(instance):
            return JsonResponse({'error': 'La IA todavía está trabajando en la petición anterior'}, status=409)
        turn = start_turn(instance, request.user, text or 'Revisa los archivos adjuntos.', modules, files)
        enqueue(Task.Kind.AI_CHAT, instance, request.user, turn=turn.pk)
        return JsonResponse(_ai_conversation(instance))
    return JsonResponse(_ai_conversation(instance))


@login_required
@require_POST
def instance_ai_stop(request, pk):
    """Ask the running request to stop after its current step."""
    from django.core.cache import cache
    from ..services.ai_assistant import stop_key
    instance = get_instance_for_user(request.user, pk, manage=True)
    task = _ai_running_task(instance)
    if task is None:
        return JsonResponse({'error': 'No hay ninguna petición en curso'}, status=400)
    if task.status == Task.Status.PENDING:
        task.status, task.result = Task.Status.FAILED, 'Cancelada antes de empezar'
        task.save(update_fields=['status', 'result'])
    else:
        cache.set(stop_key(task.params['turn']), True, 3600)
    return JsonResponse({'ok': True})


@login_required
@require_POST
def instance_ai_reset(request, pk):
    instance = get_instance_for_user(request.user, pk, manage=True)
    if _ai_running_task(instance):
        return JsonResponse({'error': 'Espera a que la IA termine o detenla antes de borrar la conversación'}, status=409)
    for attachment in AIAttachment.objects.filter(message__instance=instance):
        attachment.file.delete(save=False)
    instance.ai_messages.all().delete()
    return JsonResponse({'ok': True})


@login_required
@require_POST
def instance_pull(request, pk):
    """Pull the repositories of the instance and restart Odoo, in the worker."""
    from django.urls import reverse
    instance = get_instance_for_user(request.user, pk, manage=True)
    if not instance.github_repo and not instance.repositories.exists():
        messages.error(request, 'La instancia no tiene repositorios que actualizar')
        return redirect(reverse('instance-detail', args=[pk]) + '#modules')
    enqueue(Task.Kind.PULL_REPOS, instance, request.user)
    messages.success(request, 'Actualizando los repositorios: sigue el progreso en «Tareas recientes»')
    return redirect(reverse('instance-detail', args=[pk]) + '#tasks')


@login_required
@require_POST
def instance_browser(request, pk):
    """Google Chrome in the Odoo container (WhatsApp Web): installed now and again on every deploy, or no more."""
    from django.urls import reverse
    instance = get_instance_for_user(request.user, pk, manage=True)
    enable = request.POST.get('enable') == '1'
    instance.browser = enable
    instance.save(update_fields=['browser'])
    if enable:
        enqueue(Task.Kind.INSTALL_BROWSER, instance, request.user)
        messages.success(request, 'Instalando Google Chrome: sigue el progreso en «Tareas recientes». Se reinstala solo en cada despliegue.')
        return redirect(reverse('instance-detail', args=[pk]) + '#tasks')
    messages.success(request, 'Google Chrome ya no se instalará: desaparece del contenedor en el próximo despliegue.')
    return redirect(reverse('instance-detail', args=[pk]) + '#modules')


@login_required
@require_POST
def instance_repo_add(request, pk):
    from ..repository_models import add_instance_repository
    instance = get_instance_for_user(request.user, pk, manage=True)
    repository, error = add_instance_repository(instance, request.POST.get('url'), request.POST.get('branch'))
    if error:
        messages.error(request, error)
    else:
        messages.success(request, f'Repositorio {repository.slug} añadido. Despliega la instancia para aplicarlo.')
    from django.urls import reverse
    return redirect(reverse('instance-detail', args=[pk]) + '#modules')


@login_required
@require_POST
def instance_repo_remove(request, pk, repo_id):
    instance = get_instance_for_user(request.user, pk, manage=True)
    repository = instance.repositories.filter(pk=repo_id).first()
    if repository:
        repository.delete()
        messages.success(request, f'Repositorio {repository.slug} quitado. Despliega la instancia para aplicarlo.')
    from django.urls import reverse
    return redirect(reverse('instance-detail', args=[pk]) + '#modules')


@login_required
def instance_ai_modules(request, pk):
    """Custom modules of the instance, for @mentions in the AI chat."""
    from ..services.ai_assistant import find_custom_modules
    instance = get_instance_for_user(request.user, pk, manage=True)
    return JsonResponse({'modules': find_custom_modules(instance)})


@login_required
@require_POST
@recent_auth_required
def instance_admin_login(request, pk):
    """Open Odoo as its administrator through a signed, one-time, 60-second link."""
    import hashlib
    import hmac
    import secrets
    import time
    from urllib.parse import urlencode
    from ..services.docker_service import admin_login_secret
    from ..permissions import require
    instance = get_instance_for_user(request.user, pk)
    require(request.user, instance, 'admin_login')
    database = instance.database_name
    if not database:
        try:
            service = DockerService(instance)
            db_container = service.client.containers.get(f'db_{instance.name}')
            if db_container.status != 'running':
                messages.error(request, 'La base de datos de la instancia está parada: pulsa Restart para arrancarla')
                return redirect('instance-detail', pk=pk)
            databases = service._list_user_databases(db_container)
        except Exception:
            databases = []
        if not databases:
            if instance.tasks.filter(kind=Task.Kind.CREATE_DATABASE, status__in=[Task.Status.PENDING, Task.Status.RUNNING]).exists():
                messages.info(request, 'La base de datos de la instancia se está creando: espera a que termine la tarea '
                                       '«Crear base de datos» en Tareas recientes')
            else:
                messages.error(request, 'La instancia todavía no tiene base de datos: créala en Information → Crear base de datos')
            return redirect('instance-detail', pk=pk)
        database = databases[0]
    from ..audit import record
    record(request, 'admin_login', instance.name, f'Base de datos {database}')
    expires, nonce = str(int(time.time()) + 60), secrets.token_urlsafe(16)
    signature = hmac.new(admin_login_secret(instance).encode(), f'{database}:{expires}:{nonce}'.encode(), hashlib.sha256).hexdigest()
    query = urlencode({'db': database, 'exp': expires, 'nonce': nonce, 'sig': signature})
    return HttpResponseRedirect(f'{instance.url.rstrip("/")}/community_sh/login?{query}')


@login_required
@require_POST
def instance_install_named_module(request, pk):
    """Install (or update) a module that is already in the addons path, by its technical name, in every database."""
    import re as _re
    from django.urls import reverse
    instance = get_instance_for_user(request.user, pk, manage=True)
    module = request.POST.get('module', '').strip()
    if not _re.fullmatch(r'[a-z0-9_]{2,64}', module):
        messages.error(request, 'Nombre técnico no válido: minúsculas, números y guiones bajos (p. ej. community_sh_theme)')
        return redirect(reverse('instance-detail', args=[pk]) + '#modules')
    upgrade = request.POST.get('upgrade') == '1'
    enqueue(Task.Kind.AI_MODULE, instance, request.user, module=module, upgrade=upgrade, label=module)
    messages.success(request, f'{"Actualizando" if upgrade else "Instalando"} {module} en todas las bases de la instancia: '
                              'sigue el progreso en «Tareas recientes»')
    return redirect(reverse('instance-detail', args=[pk]) + '#tasks')


@login_required
@require_POST
@recent_auth_required(json=True)
def instance_secret(request, pk, kind):
    """A password of the instance, asked when shown or copied on its page (each time goes to the audit log)."""
    from ..audit import record
    instance = get_instance_for_user(request.user, pk, manage=True)
    if kind == 'master':
        value = instance.master_password
    elif kind == 'admin':
        value = instance.admin_password
    else:
        return JsonResponse({'error': 'unknown'}, status=404)
    record(request, f'secret_{kind}_password', instance.name)
    data = {'value': value}
    if kind == 'admin':
        # The page may be older than a reset or a change inside Odoo: the login that goes with this password now
        data['login'] = sync_admin_login(instance) or 'admin'
    response = JsonResponse(data)
    response['Cache-Control'] = 'no-store'
    return response


@login_required
@require_POST
@recent_auth_required
def instance_db_manager(request, pk):
    """Information → Gestor de bases de datos de Odoo: open or close it (Traefik now, list_db on the next deploy)."""
    from django.urls import reverse
    from ..audit import record
    from ..traefik_service import TraefikService
    instance = get_instance_for_user(request.user, pk, manage=True)
    instance.odoo_db_manager = request.POST.get('open') == '1'
    instance.save(update_fields=['odoo_db_manager'])
    TraefikService.generate_instance_config(instance)
    record(request, 'db_manager', instance.name, 'Abierto' if instance.odoo_db_manager else 'Cerrado')
    if instance.odoo_db_manager:
        messages.warning(request, 'Gestor de bases de datos abierto a internet: protegido solo por la Master Password. '
                                  'Ciérralo cuando acabes. Odoo lo permite del todo tras redesplegar.')
    else:
        messages.success(request, 'Gestor de bases de datos cerrado: bloqueado ya en el dominio; al redesplegar, '
                                  'Odoo también lo rechaza (list_db = False).')
    return redirect(reverse('instance-detail', args=[pk]))


@login_required
@require_POST
def instance_create_database(request, pk):
    """Information → Crear base de datos: the CREATE_DATABASE task (as the API), with a random admin password."""
    import secrets
    from django.urls import reverse
    from ..permissions import DATABASE_NAME_RE
    instance = get_instance_for_user(request.user, pk, manage=True)
    back = redirect(reverse('instance-detail', args=[pk]))
    name = (request.POST.get('name') or instance.name).strip()
    if not DATABASE_NAME_RE.match(name):
        messages.error(request, 'Nombre de base de datos no válido: letras, números, «_», «.» o «-»')
        return back
    lang = request.POST.get('lang', '').strip()
    if lang and not re.fullmatch(r'[a-z]{2,3}(_[A-Z]{2})?(@[a-z]+)?', lang):
        messages.error(request, 'Idioma no válido (p. ej. es_ES)')
        return back
    if instance.tasks.filter(kind=Task.Kind.CREATE_DATABASE, status__in=[Task.Status.PENDING, Task.Status.RUNNING]).exists():
        messages.info(request, 'Ya se está creando una base de datos en esta instancia')
        return back
    enqueue(Task.Kind.CREATE_DATABASE, instance, request.user, name=name, password=secrets.token_urlsafe(12), lang=lang,
            demo=request.POST.get('demo') == '1')
    messages.success(request, f'Creando la base de datos {name}: el usuario y la contraseña del administrador '
                              'aparecerán en Administrador al terminar')
    return back


@login_required
@require_POST
def instance_update_power(request, pk):
    """Information → Ahorro de memoria: stop when unused for N days, and a daily schedule (UTC)."""
    from datetime import time
    from django.urls import reverse
    from ..audit import record
    instance = get_instance_for_user(request.user, pk, manage=True)
    back = redirect(reverse('instance-detail', args=[pk]))
    try:
        days = int(request.POST.get('auto_stop_days') or 0)
        times = {}
        for field in ('schedule_start', 'schedule_stop'):
            value = request.POST.get(field, '').strip()
            times[field] = time.fromisoformat(value) if value else None
    except ValueError:
        messages.error(request, 'Días u horas no válidos')
        return back
    if days not in (0, 3, 7, 14, 30):
        messages.error(request, 'Elige 3, 7, 14 o 30 días, o nunca')
        return back
    instance.auto_stop_days, instance.schedule_start, instance.schedule_stop = days, times['schedule_start'], times['schedule_stop']
    instance.save(update_fields=['auto_stop_days', 'schedule_start', 'schedule_stop'])
    record(request, 'instance_power', instance.name,
           f"Sin uso: {days or 'nunca'} días · horario {times['schedule_start'] or '-'} → {times['schedule_stop'] or '-'} UTC")
    messages.success(request, 'Ahorro de memoria guardado')
    return back


def refresh_sources(user, instance):
    """Instances whose data this one can take: the same Odoo version, managed by the user, not itself."""
    sources = [i for i in instances_for(user).filter(odoo_version=instance.odoo_version).exclude(pk=instance.pk)
               .select_related('project').order_by('name') if can_manage(user, i)]
    # The one it was copied from first
    return sorted(sources, key=lambda i: i.pk != instance.copied_from_id)


@login_required
@require_POST
def instance_refresh_data(request, pk):
    """Replace this instance's data with another's (staging from production), as a task."""
    from django.urls import reverse
    from ..audit import record
    instance = get_instance_for_user(request.user, pk, manage=True)
    back = redirect(reverse('instance-detail', args=[pk]) + '#backups')
    source = next((i for i in refresh_sources(request.user, instance) if str(i.pk) == request.POST.get('source')), None)
    if source is None:
        messages.error(request, 'Elige una instancia de la misma versión de Odoo que gestiones')
        return back
    if request.POST.get('confirm', '').strip() != instance.name:
        messages.error(request, f'Para confirmar escribe el nombre de esta instancia: {instance.name}')
        return back
    neutralize = request.POST.get('neutralize') == '1'
    enqueue(Task.Kind.REFRESH_DATA, instance, request.user, source=source.pk, neutralize=neutralize)
    record(request, 'refresh_data', instance.name, f'Desde {source.name}' + ('' if neutralize else ' · sin neutralizar'))
    messages.success(request, f'Refrescando {instance.name} con los datos de {source.name}: sigue el progreso en «Tareas recientes»')
    return redirect(reverse('instance-detail', args=[pk]) + '#tasks')


def server_targets(instance):
    from ..services.server_moves import move_targets
    return move_targets(instance)


@login_required
@superuser_required
@require_POST
@recent_auth_required
def instance_move_server(request, pk):
    """Move the instance to another server (a task): its Odoo stops while its data travels."""
    from django.urls import reverse
    from ..services.server_moves import queue_move, server_label
    instance = get_object_or_404(Instance, pk=pk)
    try:
        task = queue_move(instance, request.user, request.POST.get('server', ''), request.POST.get('confirm', ''))
    except ValueError as e:
        messages.error(request, str(e))
        return redirect('instance-detail', pk=pk)
    from ..server_models import Server
    target = Server.objects.filter(pk=task.params['server']).first() if task.params.get('server') else None
    messages.success(request, f'Moviendo {instance.name} a {server_label(target)}: sigue el progreso en «Tareas recientes»')
    return redirect(reverse('instance-detail', args=[pk]) + '#tasks')


@login_required
def instance_offsite_copies(request, pk):
    """The copies of the instance in the S3 bucket (its Backups tab)."""
    from ..services import offsite
    instance = get_instance_for_user(request.user, pk, manage=True)
    try:
        return JsonResponse({'copies': offsite.instance_copies(instance)})
    except Exception as e:
        return JsonResponse({'copies': [], 'error': str(e)[:300]}, status=502)


@login_required
@require_POST
@recent_auth_required
def instance_offsite_restore(request, pk):
    """Restore one of its copies in the bucket over the instance, as a task."""
    from django.urls import reverse
    from ..audit import record
    from ..services.offsite import offsite_config, prefix
    instance = get_instance_for_user(request.user, pk, manage=True)
    key = request.POST.get('key', '')
    config = offsite_config()
    if config is None or not key.startswith(f'{prefix(config)}{instance.name}/'):
        messages.error(request, 'Esa copia no es de esta instancia')
        return redirect(reverse('instance-detail', args=[pk]) + '#backups')
    enqueue(Task.Kind.OFFSITE_RESTORE, instance, request.user, key=key)
    record(request, 'offsite_restore', instance.name, key)
    messages.success(request, 'Restauración desde S3 en cola: sigue el progreso en «Tareas recientes»')
    return redirect(reverse('instance-detail', args=[pk]) + '#tasks')


@login_required
def instance_usage(request, pk):
    """CPU and RAM the instance uses right now (Odoo + PostgreSQL), loaded by its page in the background."""
    from ..services.metrics import single_instance_usage
    instance = get_instance_for_user(request.user, pk, manage=True)
    try:
        usage = single_instance_usage(instance)
    except Exception:
        usage = None
    return JsonResponse({'usage': usage})


@login_required
@require_POST
def instance_update_memory(request, pk):
    """Memory cap of the Odoo container: applied right away to a running one (and checked every minute by the worker)."""
    from django.urls import reverse
    from ..models import validate_memory_limit
    instance = get_instance_for_user(request.user, pk, manage=True)
    try:
        value = int(request.POST.get('memory_limit_mb', ''))
        validate_memory_limit(value)
    except (ValueError, ValidationError) as e:
        messages.error(request, getattr(e, 'messages', ['Escribe un número de MB'])[0])
        return redirect(reverse('instance-detail', args=[pk]))
    from ..audit import record
    record(request, 'instance_memory', instance.name, f'{instance.memory_limit_mb} → {value} MB')
    from ..quotas import quota_problem
    problem = quota_problem(instance.project, add_instances=0, add_memory_mb=value or 1536, exclude=instance)
    if problem:
        messages.error(request, problem)
        return redirect(reverse('instance-detail', args=[pk]))
    instance.memory_limit_mb = value
    instance.save(update_fields=['memory_limit_mb'])
    if value:
        try:
            DockerService(instance).apply_memory_limits([instance])
        except Exception:
            pass  # the worker applies it within a minute
        messages.success(request, f'Límite de memoria: {value} MB, aplicado sin reiniciar')
    else:
        messages.success(request, 'Sin límite de memoria: se aplica en el próximo despliegue')
    return redirect(reverse('instance-detail', args=[pk]))


@login_required
@require_POST
@recent_auth_required
def instance_reset_admin_password(request, pk):
    """A new password for the Odoo administrator (the one given, or a random one), shown afterwards in the instance page."""
    from django.urls import reverse
    instance = get_instance_for_user(request.user, pk, manage=True)
    from ..audit import record
    from ..tasks import queue_admin_password_reset
    try:
        queue_admin_password_reset(instance, request.user, request.POST.get('password', ''))
        record(request, 'reset_admin_password', instance.name)
    except ValueError as e:
        messages.error(request, str(e))
        return redirect(reverse('instance-detail', args=[pk]))
    messages.success(request, 'Cambiando la contraseña del administrador: sigue el progreso en «Tareas recientes»')
    return redirect(reverse('instance-detail', args=[pk]) + '#tasks')


@login_required
@require_POST
def instance_move(request, pk):
    """Move the instance to another of your projects. Its address (subdomain) stays the same."""
    from ..permissions import managed_projects_for
    instance = get_instance_for_user(request.user, pk, manage=True)
    target = managed_projects_for(request.user).filter(pk=request.POST.get('project') or 0).first()
    from ..quotas import quota_problem
    moving = target is not None and target.pk != instance.project_id
    problem = quota_problem(target, add_memory_mb=instance.memory_limit_mb or 1536) if moving else None
    if target is None:
        messages.error(request, 'Elige uno de tus proyectos')
    elif problem:
        messages.error(request, problem)
    elif moving:
        from ..audit import record
        record(request, 'instance_moved', instance.name, f'De {instance.project.name if instance.project else "-"} a {target.name}')
        instance.project = target
        instance.save(update_fields=['project'])
        messages.success(request, f'Instancia movida al proyecto «{target.name}». Su dirección no cambia.')
    return redirect('instance-detail', pk=pk)
