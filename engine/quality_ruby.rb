# frozen_string_literal: true

# Parse only. No Bundler, project load path or configuration.
require "ripper"
require "json"

class Parser < Ripper::SexpBuilderPP
  attr_reader :line

  def on_parse_error(*)
    @line ||= lineno
    super
  end
end

class Review
  def initialize(index)
    @index = index
    @results = []
  end

  def run(source)
    parser = Parser.new(source)
    tree = parser.parse
    return [[@index, "rb.syntax", parser.line || 1]] if tree.nil? || parser.error?

    visit(tree)
    Ripper.lex(source).each do |pos, kind, text, _state|
      next unless kind == :on_comment && text.match?(/\A#\s*rubocop:\s*(?:disable|todo)\b/i)
      next if text.match?(/\s(?:--|#)\s*\S/)

      @results << [@index, "rb.suppression", pos.first]
    end
    @results.uniq
  end

  private

  def method_name(node)
    node[3][1] if node.is_a?(Array) && node[3].is_a?(Array)
  end

  def literal?(node)
    return false unless node.is_a?(Array)
    return true if node.first == :symbol_literal
    if %i[string_literal dyna_symbol].include?(node.first)
      parts = node[1]
      return parts.is_a?(Array) && parts.drop(1).all? { |s| s.first == :@tstring_content }
    end
    if node.first == :call && method_name(node) == "freeze"
      return literal?(node[1])
    end

    false
  end

  def interpolated?(node)
    return false unless node.is_a?(Array)
    case node.first
    when :string_literal
      !literal?(node)
    when :binary
      [:+, :%].include?(node[2]) && node.dig(1, 0) == :string_literal && !literal?(node[3])
    when :string_concat
      interpolated?(node[1]) || interpolated?(node[2])
    when :array
      interpolated?(node.dig(1, 0))
    else
      false
    end
  end

  def request_params?(node)
    return false unless node.is_a?(Array)
    case node.first
    when :vcall, :var_ref
      node.dig(1, 1) == "params"
    when :aref, :method_add_arg
      request_params?(node[1])
    when :call
      %w[require fetch dig].include?(method_name(node)) && request_params?(node[1])
    else
      false
    end
  end

  def scoped?(arg)
    return false unless arg.is_a?(Array) && %i[bare_assoc_hash hash].include?(arg.first)
    pairs = arg.first == :hash ? arg.dig(1, 1) : arg[1]
    Array(pairs).any? do |pair|
      next false unless pair.first == :assoc_new
      key = pair[1]
      name = key.first == :symbol_literal ? key.dig(1, 1, 1) : key[1]
      %w[only except if unless].include?(name.to_s.delete_suffix(":"))
    end
  end

  def call(receiver, token, args)
    return unless token.is_a?(Array)
    line = token[2][0]
    name = token[1]
    args = args[1] if args.is_a?(Array) && args.first == :arg_paren
    list = args.is_a?(Array) && args.first == :args_add_block ? args[1] : []
    return unless list.is_a?(Array)
    first = list.first
    case name
    when "send", "__send__", "public_send"
      # A symbol and a quoted string can both be static. A quoted symbol may interpolate.
      if first && !literal?(first)
        @results << [@index, "rb.dynamic-send", line]
      end
    when "where", "having", "find_by_sql", "order", "joins", "execute", "not"
      return if name == "not" && (!receiver.is_a?(Array) || method_name(receiver) != "where")
      @results << [@index, "rb.sql-value", line] if interpolated?(first)
    when "permit!", "to_unsafe_h", "to_unsafe_hash"
      @results << [@index, "rb.unfiltered-params", line] if request_params?(receiver)
    when "skip_before_action"
      @results << [@index, "rb.unscoped-skip", line] unless list.any? { |x| scoped?(x) }
    when "update_column", "update_columns"
      @results << [@index, "rb.direct-write", line] if first
    end
  end

  def visit(node)
    return unless node.is_a?(Array)
    case node.first
    when :method_add_arg
      target = node[1]
      if target.first == :call
        call(target[1], target[3], node[2])
      elsif target.first == :fcall
        call(nil, target[1], node[2])
      end
    when :command
      call(nil, node[1], node[2])
    when :command_call
      call(node[1], node[3], node[4])
    when :call
      # Bare property access has no argument wrapper.
      call(node[1], node[3], nil) if %w[permit! to_unsafe_h to_unsafe_hash].include?(method_name(node))
    end
    node.each { |child| visit(child) if child.is_a?(Array) }
  end
end

inputs = JSON.parse(STDIN.read)
findings = inputs.each_with_index.flat_map { |(_, text), index| Review.new(index).run(text) }
puts JSON.generate(tool: "Ruby #{RUBY_VERSION} Ripper", findings: findings)
