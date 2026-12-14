from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import redirect, render

from assistant.models import ChatMessage
from assistant.services import (
    SUGGESTED_QUESTIONS_CUSTOMER,
    SUGGESTED_QUESTIONS_DRIVER,
    SUGGESTED_QUESTIONS_STAFF,
    ask_business_assistant,
)


@login_required
def assistant_chat(request):
    """Interactive AI / Rule-Based Transport Business Assistant page and AJAX endpoint."""
    if request.method == 'POST':
        question = request.POST.get('question', '').strip()
        if not question:
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({'error': 'Please enter a question.'}, status=400)
            messages.error(request, 'Please enter a question.')
            return redirect('assistant:chat')

        reply = ask_business_assistant(request, question)
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({
                'ok': True,
                'question': question,
                'answer': reply.message,
                'provider': reply.get_provider_display(),
                'structured_data': reply.structured_data,
                'created_at': reply.created_at.strftime('%Y-%m-%d %H:%M'),
            })
        return redirect('assistant:chat')

    history = ChatMessage.objects.filter(user=request.user).order_by('-created_at')[:30]
    history = list(reversed(history))

    if request.user.is_driver:
        suggestions = SUGGESTED_QUESTIONS_DRIVER
    elif request.user.is_customer:
        suggestions = SUGGESTED_QUESTIONS_CUSTOMER
    else:
        suggestions = SUGGESTED_QUESTIONS_STAFF

    return render(request, 'assistant/chat.html', {
        'chat_history': history,
        'suggestions': suggestions,
        'gemini_configured': bool(getattr(settings, 'GEMINI_API_KEY', '')),
    })


@login_required
def assistant_clear(request):
    if request.method == 'POST':
        ChatMessage.objects.filter(user=request.user).delete()
        messages.info(request, 'Chat history cleared.')
    return redirect('assistant:chat')
